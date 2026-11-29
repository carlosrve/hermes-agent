"""One-tick session-wake contracts against real isolated kanban/state databases."""

import asyncio
import hashlib
import importlib
import json
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_notify as notify
from persistence.core.errors import AuthorityRefusal
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_session
from tests.fixtures.storage_read import transcript_rows
from tests.tui_gateway.test_session_wake_delivery import finish
from tools import bot_live_delivery as mailbox

pytest_plugins = (
    "tests.gateway.test_session_bot_retry",
    "tests.tui_gateway.test_session_wake_delivery",
)


def tick(**kwargs):
    # Import within the test: each scenario is collected and fails for the missing public API.
    return importlib.import_module("tui_gateway.session_wake").kanban_wake_tick(
        **kwargs
    )


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_BOARD", raising=False)
    kb.create_board("wake-tests")
    return "wake-tests"


@pytest.fixture
def local(tmp_path, board):
    db = open_persistence(profile_scope(home=tmp_path))
    seed_session(db, "local-target", "tui", title="Planning")
    try:
        yield SimpleNamespace(home=tmp_path, sid="local-target", db=db)
    finally:
        db.close()


def subscribe(board, sid, *, thread_id=None):
    conn = kbc.connect(board=board)
    try:
        task = kb.create_task(conn, title="wake contract", assignee="worker")
        notify.add_notify_sub(
            conn, task_id=task, platform="tui", chat_id=sid, thread_id=thread_id
        )
        before = notify.list_notify_subs(conn, task_id=task)[0]["last_event_id"]
        kb.complete_task(conn, task, summary="completed witness")
        _cursor, events = notify.unseen_events_for_sub(
            conn, task_id=task, platform="tui", chat_id=sid, thread_id=thread_id
        )
        return task, before, events
    finally:
        conn.close()


def subs(board, task):
    conn = kbc.connect(board=board)
    try:
        return notify.list_notify_subs(conn, task_id=task)
    finally:
        conn.close()


def expected_id(board, task, sid, events, thread_id=None):
    parts = [
        "kanban",
        board,
        task,
        "tui",
        sid,
        thread_id or None,
        events[0].id,
        events[-1].id,
    ]
    return hashlib.sha256(
        json.dumps(parts, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


@pytest.mark.parametrize("thread_id", [None, "", "topic-ñ"])
def test_sw11_s1_cold_tick_admits_before_cursor_with_canonical_identity(
    local, board, thread_id
):
    """SW-10, SW-11, SW-15, SW-16: completed cold subscription admits once before its cursor moves."""
    task, before, events = subscribe(board, local.sid, thread_id=thread_id)
    calls = []

    def deliver(
        profile_home, session_id, message, *, delivery_id, notification_category, source
    ):
        assert subs(board, task)[0]["last_event_id"] == before
        calls.append(
            (
                profile_home,
                session_id,
                message,
                delivery_id,
                notification_category,
                source,
            )
        )
        return {
            "status": "queued",
            "delivery_id": delivery_id,
            "session_id": session_id,
        }

    result = tick(profile_home=local.home, boards=[board], deliver=deliver)
    assert len(result) == len(calls) == 1
    home, sid, message, key, category, source = calls[0]
    assert home == local.home and sid == local.sid
    assert task in message and "completed witness" in message
    assert (category, source) == ("diagnostic", "kanban")
    assert key == expected_id(board, task, local.sid, events, thread_id)
    assert (result[0].delivery_id, result[0].outcome, result[0].status) == (
        key,
        "delivered",
        "queued",
    )
    assert subs(board, task)[0]["last_event_id"] == events[-1].id
    assert tick(profile_home=local.home, boards=[board], deliver=deliver) == []
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "crash", [False, True], ids=["completed", "crash-before-claim"]
)
async def test_sw11_s2_admitted_then_unclaimed_replay_runs_one_turn(
    native_wake, board, monkeypatch, crash
):
    """SW-1, SW-5, SW-7, SW-11: normal completion and crash replay persist one attributed, silent wake turn."""
    from gateway.session_bot import deliver as authority_deliver

    wake = native_wake
    assert wake.sid not in wake.authority.sessions
    task, before, events = subscribe(board, wake.sid)
    loop = asyncio.get_running_loop()
    calls = []
    receipts = []

    def rpc(home, payload):
        assert home == wake.home
        receipt = asyncio.run_coroutine_threadsafe(
            authority_deliver(wake.connection, payload), loop
        ).result(10)
        receipts.append(receipt)
        return receipt

    monkeypatch.setattr(mailbox, "authority_delivery", rpc)

    class CrashAfterAdmission(RuntimeError):
        pass

    def deliver(
        profile_home, session_id, message, *, delivery_id, notification_category, source
    ):
        calls.append(delivery_id)
        receipt = mailbox.deliver_to_session(
            profile_home,
            session_id,
            message,
            delivery_id=delivery_id,
            notification_category=notification_category,
            source=source,
        )
        if crash and len(calls) == 1:
            raise CrashAfterAdmission("admitted; no cursor acknowledgement")
        return receipt

    # A failed tick may propagate the producer failure or report retry, but cannot acknowledge it.
    try:
        result = await asyncio.to_thread(
            tick, profile_home=wake.home, boards=[board], deliver=deliver
        )
    except CrashAfterAdmission:
        assert crash
    assert len(receipts) == 1, (
        "the first attempt must actually have admitted, not failed before sending"
    )
    key = expected_id(board, task, wake.sid, events)
    if crash:
        assert subs(board, task)[0]["last_event_id"] == before
        result = await asyncio.to_thread(
            tick, profile_home=wake.home, boards=[board], deliver=deliver
        )
        assert calls == [key, key]
        assert receipts[0]["admission_id"] == receipts[1]["admission_id"]
        assert result[0].outcome == "duplicate"
    else:
        assert calls == [key]
        assert result[0].outcome == "delivered"
    await finish(wake, receipts[-1])
    rows = transcript_rows(wake.authority.persistence, wake.sid)
    turns = [row for row in rows if row["display_kind"] == "session_wake"]
    assert len(turns) == 1
    assert {
        name: turns[0]["display_metadata"][name] for name in ("source", "origin_id")
    } == {"source": "kanban", "origin_id": key}
    assert [row["content"] for row in rows if row["role"] == "assistant"] == [
        "wake answered"
    ]
    assert len(wake.observations) == 1
    author = wake.observations[0]["turn_author"]
    assert author["is_bot"] is True and author["id"] != wake.connection.actor.subject
    assert (
        wake.observations[0]["persist_user_display_metadata"]["notification_category"]
        == "diagnostic"
    )
    assert subs(board, task)[0]["last_event_id"] == events[-1].id
    assert (
        await asyncio.to_thread(
            tick, profile_home=wake.home, boards=[board], deliver=deliver
        )
        == []
    )


@pytest.mark.parametrize(
    "reason", ["not_found", "profile_mismatch", "permission_denied"]
)
def test_sw13_s5_owned_scan_then_final_refusal_removes_subscription(
    local, board, reason, monkeypatch
):
    """SW-4, SW-13/D-SW-1: only a previously recognized local subscription is removed on final refusal."""
    task, before, events = subscribe(board, local.sid)
    seen = []
    removed_at = []
    remove = notify.remove_notify_sub

    def record_removal(conn, **kwargs):
        removed_at.append(
            notify.list_notify_subs(conn, task_id=task)[0]["last_event_id"]
        )
        return remove(conn, **kwargs)

    monkeypatch.setattr(notify, "remove_notify_sub", record_removal)

    def deliver(
        profile_home, session_id, message, *, delivery_id, notification_category, source
    ):
        seen.append(delivery_id)
        assert subs(board, task)[0]["last_event_id"] == before
        # The target was present at scan. Model the deletion/refusal at the admission boundary.
        if reason == "not_found":
            local.db.sessions.delete(session_id, media_root=str(local.home / "media"))
        raise AuthorityRefusal(reason)

    result = tick(profile_home=local.home, boards=[board], deliver=deliver)
    assert seen == [expected_id(board, task, local.sid, events)]
    assert (result[0].outcome, result[0].status) == ("final_removed", reason)
    assert removed_at == [events[-1].id]
    assert subs(board, task) == []
    assert tick(profile_home=local.home, boards=[board], deliver=deliver) == []


def test_sw10_s5_foreign_absent_subscription_is_untouched(local, board):
    """SW-10/D-SW-1: an absent-at-scan target belongs elsewhere; do not deliver, advance or unsubscribe."""
    task, before, _events = subscribe(board, "foreign-session")

    def forbidden(*_args, **_kwargs):
        pytest.fail("foreign session must not reach delivery")

    result = tick(profile_home=local.home, boards=[board], deliver=forbidden)
    assert len(result) == 1
    assert (result[0].outcome, result[0].status) == ("ignored_foreign", "")
    assert len(subs(board, task)) == 1
    assert subs(board, task)[0]["last_event_id"] == before


@pytest.mark.parametrize("reason", ["session_busy", "queue_full"])
def test_sw13_s6_owner_refusal_retries_identical_id_without_cursor_loss(
    local, board, reason
):
    """SW-4, SW-11, SW-13: a busy/full owner retains the event and next tick retries the exact id."""
    task, before, events = subscribe(board, local.sid)
    calls = []

    def deliver(
        profile_home, session_id, message, *, delivery_id, notification_category, source
    ):
        calls.append((delivery_id, message))
        if len(calls) == 1:
            raise AuthorityRefusal(reason)
        return {
            "status": "queued",
            "delivery_id": delivery_id,
            "session_id": session_id,
        }

    first = tick(profile_home=local.home, boards=[board], deliver=deliver)
    assert (first[0].outcome, first[0].status) == ("retry", reason)
    assert subs(board, task)[0]["last_event_id"] == before
    second = tick(profile_home=local.home, boards=[board], deliver=deliver)
    assert calls[0] == calls[1]
    assert calls[0][0] == expected_id(board, task, local.sid, events)
    assert second[0].outcome == "delivered"
    assert subs(board, task)[0]["last_event_id"] == events[-1].id
    assert tick(profile_home=local.home, boards=[board], deliver=deliver) == []


def test_sw10_s7_loaded_session_is_left_to_its_existing_poller(local, board):
    """SW-6, SW-10, SW-16: an already-loaded session consumes no cold-watch delivery or cursor."""
    task, before, _events = subscribe(board, local.sid)

    def forbidden(*_args, **_kwargs):
        pytest.fail("loaded session must be left to the existing per-session poller")

    assert (
        tick(
            profile_home=local.home,
            loaded_session_ids=[local.sid],
            boards=[board],
            deliver=forbidden,
        )
        == []
    )
    assert subs(board, task)[0]["last_event_id"] == before


def test_sw12_distinct_subscriptions_to_one_session_do_not_coalesce(local, board):
    """SW-12, SW-15: distinct task subscriptions to one session retain separate deliveries and cursors."""
    tasks = [subscribe(board, local.sid) for _ in range(2)]
    calls = []

    def deliver(
        profile_home, session_id, message, *, delivery_id, notification_category, source
    ):
        calls.append((delivery_id, message))
        return {
            "status": "queued",
            "delivery_id": delivery_id,
            "session_id": session_id,
        }

    result = tick(profile_home=local.home, boards=[board], deliver=deliver)
    assert len(result) == len(calls) == 2
    assert {key for key, _message in calls} == {
        expected_id(board, task, local.sid, events) for task, _before, events in tasks
    }
    assert [row.task_id for row in result] == sorted(
        task for task, _before, _events in tasks
    )
    for task, _before, events in tasks:
        assert subs(board, task)[0]["last_event_id"] == events[-1].id


def test_sw12_event_range_coalesces_in_order_and_archive_removes_only_after_done(
    local, board
):
    """SW-12, SW-14, SW-15: one subscription batches ordered events, survives done, and retires at archive."""
    task, _before, _events = subscribe(board, local.sid)
    conn = kbc.connect(board=board)
    try:
        # Reopen exactly as the existing kanban poller fixture does before completing again.
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (task,))
            kb._append_event(conn, task, "status", {"status": "ready"})
        kb.complete_task(conn, task, summary="third event witness")
        _cursor, events = notify.unseen_events_for_sub(
            conn, task_id=task, platform="tui", chat_id=local.sid
        )
    finally:
        conn.close()
    assert len(events) >= 3, "fixture must contain several unseen notification events"
    calls = []

    def deliver(
        profile_home, session_id, message, *, delivery_id, notification_category, source
    ):
        calls.append((delivery_id, message))
        return {
            "status": "queued",
            "delivery_id": delivery_id,
            "session_id": session_id,
        }

    result = tick(profile_home=local.home, boards=[board], deliver=deliver)
    assert len(result) == len(calls) == 1
    assert calls[0][0] == expected_id(board, task, local.sid, events)
    assert calls[0][1].index("completed witness") < calls[0][1].index("ready")
    assert calls[0][1].index("ready") < calls[0][1].index("third event witness")
    assert len(subs(board, task)) == 1
    conn = kbc.connect(board=board)
    try:
        kb.archive_task(conn, task)
    finally:
        conn.close()
    tick(profile_home=local.home, boards=[board], deliver=deliver)
    assert subs(board, task) == []


def test_sw16_loop_returns_a_nonblocking_stop(local):
    """SW-16: the public loop lifecycle exposes an immediately callable stop, without a server."""
    import time

    module = importlib.import_module("tui_gateway.session_wake")
    stop = module.start_kanban_wake_loop(
        profile_home=local.home, loaded_session_ids=lambda: ()
    )
    assert callable(stop)
    started = time.monotonic()
    stop()
    assert time.monotonic() - started < 2
