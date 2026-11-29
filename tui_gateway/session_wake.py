"""Kanban wake for subscribed sessions this process does not hold loaded (spec SW-10…SW-16).

One process-level loop walks ``kanban_notify_subs`` rows addressed to a local ``tui``
session that is absent from the authority's live registry, and admits their unseen
terminal events through the same durable delivery gate the live per-session poller
uses. The per-session poller keeps owning loaded sessions; this module never replaces
it and never runs a turn of its own (SW-D1: one gate, no second queue).

Admission happens before the cursor moves: the delivery id is deterministic over the
whole coalesced event range, ``deliver_to_session`` is called first, and only then is
``last_event_id`` advanced with the existing compare-and-set claim. The watcher keeps its
own receipt of every admitted range (D-SW-10), so a crash in that window acknowledges the
prefix next tick instead of serving it again, and events that arrived after it go out as
one delivery over their own range (SW-11). A crash *inside* ``deliver`` leaves no such
receipt: the replay re-sends the same id and the mailbox answers ``duplicate`` (SW-5).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from typing import Callable
from typing import Collection
from typing import Iterable

from .session_notifications import _KANBAN_NOTIFY_KINDS, _KANBAN_POLL_SECONDS
from .session_notifications import _format_kanban_event_text

logger = logging.getLogger(__name__)

# Refusals about the delivery itself (SW-13): the subscription can never be served, so the
# cursor is advanced past the batch and the row is removed. Owner-state refusals (a busy
# session, a full FIFO, storage) are retried next tick with the same id and cursor. Admission
# refusals (D-SW-9.3) are final for this batch only: the cursor advances past them and the
# subscription stays, because a later event on the same card may still be served. On the wire only
# those known reasons are refusals at all (D-SW-12.1); anything else is an unknown outcome that is
# retried with the same id, never acknowledged.
_FINAL_REFUSALS = frozenset({"not_found", "profile_mismatch", "permission_denied"})

# D-SW-9.3: the authority's refusals of the admission itself (a malformed or conflicting request
# naming an execution the owner does not have). Known refusals, final for the batch only.
_ADMISSION_REFUSALS = frozenset({"invalid_params", "admission_conflict", "unknown_execution"})


def _known_wire_refusal(reason: str) -> bool:
    """Whether a wire reason names a refusal the authority actually made (D-SW-12.1).

    A ``GatewayRPCError`` proves nothing about admission on its own: the socket may have died
    before or after the authority committed, and ``-32603``/``unknown_method``/a bare frame are
    mapped to generic codes. Only ``_FINAL_REFUSALS``, the owner-state refusals and the D-SW-9.3
    trio are refusals; every other reason is an unknown outcome.
    """
    from gateway.session_bot import _OWNER_STATE_REFUSALS

    return (
        reason in _FINAL_REFUSALS
        or reason in _OWNER_STATE_REFUSALS
        or reason in _ADMISSION_REFUSALS
    )


def _refusal_reason(exc: BaseException) -> str:
    """The bounded reason code of a delivery refusal (D-SW-11.2).

    In-process refusals carry ``reason``; the production producer crosses the authority wire,
    where the same code arrives on ``GatewayRPCError.data['reason']`` beside a free-text
    ``wire_message`` (``_WakePayloadConflict``), so the mapping is read first.
    """
    data = getattr(exc, "data", None)
    if isinstance(data, dict) and data.get("reason"):
        return str(data["reason"])
    return str(getattr(exc, "reason", "") or exc)


@dataclass(frozen=True)
class WakeResult:
    """One coalesced delivery attempt for one subscription (SW-12, SW-16)."""

    board: str
    task_id: str
    platform: str
    chat_id: str
    thread_id: str | None
    first_event_id: int
    last_event_id: int
    delivery_id: str
    # "delivered" | "duplicate" | "ignored_foreign" | "final_removed" | "refused" | "retry"
    outcome: str
    # Receipt/refusal status; "" when the delivery gate was never called.
    status: str


def kanban_wake_id(
    board_slug: str,
    task_id: str,
    platform: str,
    chat_id: str,
    thread_id: str | None,
    first_event_id: int,
    last_event_id: int,
) -> str:
    """Canonical delivery id for a coalesced kanban wake (SW-15)."""
    parts = [
        "kanban",
        board_slug,
        task_id,
        platform,
        chat_id,
        thread_id or None,
        int(first_event_id),
        int(last_event_id),
    ]
    return hashlib.sha256(
        json.dumps(parts, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


_WAKE_RECEIPT_DIR = "session_wake_receipts"


def _wake_receipt_dir(home: Path) -> Path:
    return Path(home).resolve() / "runtime" / _WAKE_RECEIPT_DIR


def _wake_receipt_path(home: Path, delivery_id: str) -> Path:
    return _wake_receipt_dir(home) / f"{delivery_id}.json"


def _admitted_prefix_end(
    home: Path,
    board: str,
    task_id: str,
    platform: str,
    chat_id: str,
    thread_id: str | None,
    first_event_id: int,
    last_event_id: int,
) -> int | None:
    """Highest event id this watcher already admitted as ``[first_event_id..k]`` (SW-11).

    Probing the whole range's prefixes is what survives a crash between admission and the
    cursor CAS: the range an earlier tick admitted is still a prefix of the unseen events,
    so its evidence names exactly how far to advance before serving the new suffix.
    """
    folder = _wake_receipt_dir(home)
    last = int(last_event_id)
    for k in range(last, int(first_event_id) - 1, -1):
        key = kanban_wake_id(board, task_id, platform, chat_id, thread_id, first_event_id, k)
        if (folder / f"{key}.json").is_file():
            return k
        # A prefix can be durable in the mailbox without this watcher's receipt: the RPC answer
        # was lost after the authority committed, or the process died before the receipt write.
        # For a strict prefix that is proof enough (D-SW-11.1). ``k == last`` is re-sent instead,
        # so the mailbox answers ``duplicate`` and the frozen replay contract (D-SW-10) holds.
        if k < last and _already_admitted(home, key):
            return k
    return None


def _write_wake_receipt(
    home: Path,
    *,
    delivery_id: str,
    board: str,
    task_id: str,
    platform: str,
    chat_id: str,
    thread_id: str | None,
    first_event_id: int,
    last_event_id: int,
    message: str,
    status: str,
) -> None:
    """Record an admitted range here, before the cursor CAS (D-SW-10).

    The 0600 file is the watcher's own evidence that ``deliver`` returned for this range; it
    keeps the raw message, while the turn and the logs are redacted.
    """
    from hermes_dir_acl import make_user_dir
    from utils import atomic_json_write

    path = _wake_receipt_path(home, delivery_id)
    make_user_dir(path.parent, mode=0o700, parents=True, exist_ok=True)
    atomic_json_write(
        path,
        {
            "delivery_id": delivery_id,
            "board": board,
            "task_id": task_id,
            "platform": platform,
            "chat_id": chat_id,
            "thread_id": thread_id,
            "first_event_id": int(first_event_id),
            "last_event_id": int(last_event_id),
            "status": status,
            "message": message,
        },
        sort_keys=True,
        fsync_dir=True,
        mode=0o600,
    )


def kanban_wake_tick(
    *,
    profile_home: Path,
    loaded_session_ids: Collection[str] | Callable[[], Collection[str]] = (),
    boards: Iterable[str] | None = None,
    deliver: Callable[..., Any] | None = None,
) -> list[WakeResult]:
    """Serve every cold ``tui`` subscription with unseen events, once (SW-16).

    ``loaded_session_ids`` are skipped outright: a live session is the per-session
    poller's. A callable is a live view, re-evaluated at the admission boundary, so a
    session that becomes live during this scan is still left to its poller. A subscription
    whose ``chat_id`` has no row in *this* profile's ``state.db`` belongs to another
    authority and is reported ``ignored_foreign`` without being delivered, advanced or
    removed (SW-10, D-SW-1).
    """
    home = Path(profile_home)
    # Keep the caller's live view: it may gain a session while this tick scans, and the
    # admission boundary rechecks it (SW-10). Production passes the registry reader itself
    # (D-SW-11.3), never a per-tick snapshot.
    loaded = _loaded_view(loaded_session_ids)
    deliver = deliver or _default_deliver()
    results: list[WakeResult] = []
    with _own_store(home) as store:
        for slug in _boards_to_scan(boards):
            results.extend(_tick_board(slug, home=home, store=store, loaded=loaded, deliver=deliver))
    results.sort(key=lambda result: (result.board, result.task_id, result.chat_id))
    return results


def start_kanban_wake_loop(
    *,
    profile_home: Path,
    loaded_session_ids: Callable[[], Collection[str]],
    interval: float = _KANBAN_POLL_SECONDS,
) -> Callable[[], None]:
    """Run :func:`kanban_wake_tick` every ``interval`` seconds; returns an idempotent stop."""
    stop = threading.Event()

    def _loop() -> None:
        while not stop.wait(interval):
            try:
                # The reader itself goes down: the tick evaluates it at the admission
                # boundary, so a session loaded mid-scan is not woken (D-SW-11.3).
                kanban_wake_tick(
                    profile_home=profile_home,
                    loaded_session_ids=loaded_session_ids,
                )
            except Exception:  # the process-level loop must never die on one bad tick
                logger.exception("kanban wake tick failed")

    from agent.memory_provider import spawn_context_thread

    # The loop is bound by its ``profile_home`` argument, so the spawner's contextvars are only
    # carried for consistency with every other off-turn thread (they do not pick the profile).
    spawn_context_thread(_loop, name="tui-kanban-wake").start()
    return stop.set


def _default_deliver() -> Callable[..., Any]:
    from tools.bot_live_delivery import deliver_to_session

    return deliver_to_session


def _boards_to_scan(boards: Iterable[str] | None) -> list[str]:
    from hermes_cli import kanban_db

    if boards is None:
        try:
            metas = kanban_db.list_boards(include_archived=False)
        except Exception as exc:
            logger.warning("kanban wake: listing boards failed: %s", exc, exc_info=True)
            return []
    else:
        metas = [{"slug": str(slug)} for slug in boards]
    # One slug per resolved database: a pinned HERMES_KANBAN_DB aliases several slugs onto one
    # board, and scanning it twice would admit the same events under two different ids.
    unique: dict[str, str] = {}
    for meta in metas:
        slug = str((meta or {}).get("slug") or kanban_db.DEFAULT_BOARD)
        try:
            db_path = (meta or {}).get("db_path") or kanban_db.kanban_db_path(slug)
            identity = str(Path(db_path).expanduser().resolve())
        except (OSError, RuntimeError, ValueError):
            identity = f"slug:{slug}"
        unique.setdefault(identity, slug)
    return list(unique.values())


@contextlib.contextmanager
def _own_store(home: Path):
    """Read-only handle on this profile's store, or ``None`` when it has none yet."""
    from persistence_assembly import open_persistence_reader, profile_scope, store_exists

    # Only opening the store is guarded: an exception raised by the tick itself must reach the
    # caller instead of being answered with a second ``yield`` (a generator cannot resume).
    try:
        exists = store_exists(profile_scope(home=home))
    except Exception as exc:
        logger.warning("kanban wake: profile store unavailable for %s: %s", home, exc, exc_info=True)
        exists = False
    if not exists:
        yield None
        return
    try:
        handle = open_persistence_reader(home)
    except Exception as exc:
        logger.warning("kanban wake: profile store unavailable for %s: %s", home, exc, exc_info=True)
        yield None
        return
    with handle as store:
        yield store


def _session_exists(store, chat_id: str) -> bool:
    if store is None or not chat_id:
        return False
    try:
        return store.sessions.get(chat_id) is not None
    except Exception as exc:
        logger.warning("kanban wake: state lookup failed for %s: %s", chat_id, exc, exc_info=True)
        return False


def _loaded_view(
    loaded: Collection[str] | Callable[[], Collection[str]],
) -> Callable[[], Collection[str]]:
    """A reader for the loaded-session set: production's callable, or a fixed collection."""
    return loaded if callable(loaded) else lambda: loaded


def _is_loaded(loaded: Collection[str], chat_id: str) -> bool:
    return any(str(session_id) == chat_id for session_id in loaded if session_id)


def _tick_board(
    slug: str,
    *,
    home: Path,
    store,
    loaded: Callable[[], Collection[str]],
    deliver: Callable[..., Any],
) -> list[WakeResult]:
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_notify as notify

    try:
        if notify.count_notify_subs(board=slug, platform="tui") == 0:
            return []
    except Exception as exc:
        logger.warning("kanban wake: board %s probe failed: %s", slug, exc, exc_info=True)
        return []
    try:
        conn = kbc.connect(board=slug)
    except Exception as exc:
        logger.warning("kanban wake: board %s unavailable: %s", slug, exc, exc_info=True)
        return []
    results: list[WakeResult] = []
    with contextlib.closing(conn):
        try:
            subs = notify.list_notify_subs(conn)
        except Exception as exc:
            logger.warning("kanban wake: board %s subscriptions unreadable: %s", slug, exc, exc_info=True)
            return []
        subs = [sub for sub in subs if str(sub.get("platform") or "").lower() == "tui"]
        subs.sort(
            key=lambda sub: (
                str(sub.get("task_id") or ""),
                str(sub.get("chat_id") or ""),
                str(sub.get("thread_id") or ""),
            )
        )
        for sub in subs:
            result = _tick_sub(conn, sub, slug=slug, home=home, store=store, loaded=loaded, deliver=deliver)
            if result is not None:
                results.append(result)
    return results


def _tick_sub(
    conn,
    sub: dict,
    *,
    slug: str,
    home: Path,
    store,
    loaded: Callable[[], Collection[str]],
    deliver: Callable[..., Any],
) -> WakeResult | None:
    from hermes_cli.gateway_client import GatewayRPCError
    from persistence.core.errors import AuthorityRefusal

    chat_id = str(sub.get("chat_id") or "")
    if not chat_id or _is_loaded(loaded(), chat_id):
        return None
    old_cursor, events = _unseen(conn, sub)
    if not events:
        return None
    task_id = str(sub.get("task_id") or "")
    platform = str(sub.get("platform") or "")
    thread_id = str(sub.get("thread_id") or "") or None
    # The session may have been loaded by the per-session poller while this scan ran: recheck
    # the live view at the admission boundary so the tick never wakes a session that became
    # live (SW-10). A snapshot here would never see it (D-SW-11.3).
    if _is_loaded(loaded(), chat_id):
        logger.debug(
            "kanban wake: session=%s loaded during the scan; left to its poller", chat_id
        )
        return None
    first_event_id = int(events[0].id)
    last_event_id = int(events[-1].id)
    delivery_id = kanban_wake_id(
        slug, task_id, platform, chat_id, thread_id, first_event_id, last_event_id
    )

    def result(outcome: str, status: str) -> WakeResult:
        return WakeResult(
            board=slug,
            task_id=task_id,
            platform=platform,
            chat_id=chat_id,
            thread_id=thread_id,
            first_event_id=first_event_id,
            last_event_id=last_event_id,
            delivery_id=delivery_id,
            outcome=outcome,
            status=status,
        )

    if not _session_exists(store, chat_id):
        # Absent at scan: another authority owns this subscription. Leave the row and its
        # cursor alone; it is not this loop's event to deliver or to retire (SW-10/D-SW-1).
        return result("ignored_foreign", "")

    admitted = _admitted_prefix_end(
        home, slug, task_id, platform, chat_id, thread_id, first_event_id, last_event_id
    )
    if admitted is not None:
        # A crash between admission and the cursor CAS left this watcher's own receipt:
        # acknowledge that prefix and serve only the events that arrived after it (SW-11).
        if not _advance_cursor(conn, sub, old_cursor, admitted):
            logger.warning(
                "kanban wake: lost cursor CAS at prefix %s for board=%s task=%s session=%s; "
                "another poller owns the range, not retrying",
                admitted, slug, task_id, chat_id,
            )
            return result("duplicate", "")
        if admitted >= last_event_id:
            logger.info(
                "kanban wake: duplicate board=%s task=%s session=%s range=%s..%s watcher receipt",
                slug, task_id, chat_id, first_event_id, last_event_id,
            )
            return result("duplicate", "")
        events = [event for event in events if int(event.id) > admitted]
        old_cursor = admitted
        first_event_id = int(events[0].id)
        delivery_id = kanban_wake_id(
            slug, task_id, platform, chat_id, thread_id, first_event_id, last_event_id
        )

    duplicate = _already_admitted(home, delivery_id)
    task = _get_task(conn, task_id)
    texts = [
        text
        for event in events
        if (text := _format_kanban_event_text(sub, task, event, slug)) is not None
    ]
    status = ""
    if texts:
        try:
            receipt = deliver(
                home,
                chat_id,
                "\n".join(texts),
                delivery_id=delivery_id,
                notification_category="diagnostic",
                source="kanban",
            )
        except (AuthorityRefusal, GatewayRPCError) as exc:
            # The real producer goes through ``_authority_rpc``, so a refusal arrives as a
            # GatewayRPCError carrying the same reason code as ``data.reason`` (D-SW-11.2).
            reason = _refusal_reason(exc)
            if isinstance(exc, GatewayRPCError) and not _known_wire_refusal(reason):
                # D-SW-12.1: an internal error, an unknown method, a bare error frame or any other
                # unmapped reason proves nothing about admission. Never acknowledge it: keep the
                # cursor and the subscription, and let the next tick resend the same id (the
                # mailbox answers ``duplicate`` if the authority did commit).
                logger.warning(
                    "kanban wake: unknown wire outcome %s for board=%s task=%s session=%s "
                    "delivery=%s; cursor kept",
                    reason, slug, task_id, chat_id, delivery_id,
                )
                return result("retry", reason)
            if reason in _FINAL_REFUSALS:
                _advance_cursor(conn, sub, old_cursor, events[-1].id)
                _remove_sub(conn, sub)
                logger.info(
                    "kanban wake: final refusal %s for board=%s task=%s session=%s delivery=%s",
                    reason, slug, task_id, chat_id, delivery_id,
                )
                return result("final_removed", reason)
            from gateway.session_bot import _OWNER_STATE_REFUSALS

            if reason in _OWNER_STATE_REFUSALS:
                logger.info(
                    "kanban wake: retrying %s for board=%s task=%s session=%s delivery=%s",
                    reason, slug, task_id, chat_id, delivery_id,
                )
                return result("retry", reason)
            # Final for this batch only: the delivery will never admit these events, but the
            # subscription may still serve later ones, so the cursor moves and the row stays.
            _advance_cursor(conn, sub, old_cursor, events[-1].id)
            logger.info(
                "kanban wake: refusal %s for board=%s task=%s session=%s delivery=%s; "
                "cursor advanced, subscription kept",
                reason, slug, task_id, chat_id, delivery_id,
            )
            return result("refused", reason)
        except Exception as exc:  # never acknowledge an admission whose outcome is unknown
            logger.warning(
                "kanban wake: delivery %s failed (%s: %s); cursor kept",
                delivery_id, type(exc).__name__, exc, exc_info=True,
            )
            return result("retry", type(exc).__name__)
        status = str((receipt or {}).get("status") or "")
        _write_wake_receipt(
            home,
            delivery_id=delivery_id,
            board=slug,
            task_id=task_id,
            platform=platform,
            chat_id=chat_id,
            thread_id=thread_id,
            first_event_id=first_event_id,
            last_event_id=last_event_id,
            message="\n".join(texts),
            status=status,
        )

    if not _advance_cursor(conn, sub, old_cursor, events[-1].id):
        # The per-session poller claimed this range while the delivery ran (the session was
        # loaded during the admission window). Log it and do not retry: that window is the one
        # documented way an event may show a duplicate informational notification.
        logger.warning(
            "kanban wake: lost cursor CAS for board=%s task=%s session=%s delivery=%s "
            "(race with the per-session poller); not retrying",
            slug, task_id, chat_id, delivery_id,
        )
        return result("duplicate" if duplicate else "delivered", status)
    if task is not None and getattr(task, "status", "") == "archived":
        _remove_sub(conn, sub)
        return result("final_removed", "archived")
    logger.info(
        "kanban wake: %s board=%s task=%s session=%s delivery=%s status=%s",
        "duplicate" if duplicate else "admitted", slug, task_id, chat_id, delivery_id, status or "-",
    )
    return result("duplicate" if duplicate else "delivered", status)


def _unseen(conn, sub: dict):
    """``(cursor_before, events)`` for one subscription; the cursor is not advanced here."""
    from hermes_cli import kanban_db_notify as notify

    task_id = str(sub.get("task_id") or "")
    platform = str(sub.get("platform") or "")
    chat_id = str(sub.get("chat_id") or "")
    thread_id = str(sub.get("thread_id") or "") or None
    cursor = notify._notify_cursor(conn, task_id, platform, chat_id, thread_id)
    if cursor is None:
        return 0, []
    _claimed, events = notify.unseen_events_for_sub(
        conn,
        task_id=task_id,
        platform=platform,
        chat_id=chat_id,
        thread_id=thread_id,
        kinds=_KANBAN_NOTIFY_KINDS,
    )
    return cursor, events


def _get_task(conn, task_id: str):
    from hermes_cli import kanban_db as kb

    try:
        return kb.get_task(conn, task_id)
    except Exception as exc:
        logger.warning("kanban wake: task %s unreadable: %s", task_id, exc, exc_info=True)
        return None


def _already_admitted(home: Path, delivery_id: str) -> bool:
    """Whether this id already holds an admission receipt (a replayed crash, SW-11)."""
    from tools import bot_live_delivery

    try:
        record = bot_live_delivery.read_delivery_result(home, delivery_id)
    except Exception as exc:
        logger.debug("kanban wake: receipt probe %s failed: %s", delivery_id, exc, exc_info=True)
        return False
    return bool(record and record.get("admission_id"))


def _advance_cursor(conn, sub: dict, expected: int, new_cursor: int) -> bool:
    """Move the cursor after admission, only if no other poller claimed the range meanwhile."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_notify as notify

    key = (
        str(sub.get("task_id") or ""),
        str(sub.get("platform") or ""),
        str(sub.get("chat_id") or ""),
        str(sub.get("thread_id") or ""),
    )
    with kb.write_txn(conn):
        moved = notify._cas_cursor(conn, key, int(new_cursor), int(expected)).rowcount > 0
    return moved


def _remove_sub(conn, sub: dict) -> None:
    from hermes_cli import kanban_db_notify as notify

    with contextlib.suppress(Exception):
        notify.remove_notify_sub(
            conn,
            task_id=str(sub.get("task_id") or ""),
            platform=str(sub.get("platform") or ""),
            chat_id=str(sub.get("chat_id") or ""),
            thread_id=str(sub.get("thread_id") or "") or None,
        )
