"""D-SW-9 regression contracts: crash prefixes, relay boundary and tick races.

Reuse the original isolated board and authority fixtures; add cases here because
round 1 is frozen. No live server, provider, timing sleeps or production state.
"""

import asyncio
import logging

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_notify as notify
from persistence.core.errors import AuthorityRefusal
from tests.tui_gateway.test_session_wake_delivery import finish, params
from tests.tui_gateway.test_session_wake_kanban_watch import (
    expected_id,
    subs,
    subscribe,
    tick,
)
from tools import bot_live_delivery as mailbox

pytest_plugins = (
    "tests.gateway.test_session_bot_retry",
    "tests.tui_gateway.test_session_wake_delivery",
    "tests.tui_gateway.test_session_wake_kanban_watch",
)


class SimulatedCrash(BaseException):
    """Bypass ordinary delivery/store recovery, as a process crash would."""


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["new-event", "title-only"])
async def test_sw11_crash_recovery_preserves_admitted_prefix(
    wake, board, monkeypatch, change
):
    """SW-11/SW-13: a receipt survives an unclaimed cursor and mutable task text."""
    from gateway.session_bot import deliver as authority_deliver

    task, before, events = subscribe(board, wake.sid)
    loop = asyncio.get_running_loop()
    receipts = []
    calls = []

    def rpc(home, payload):
        assert home == wake.home
        receipt = asyncio.run_coroutine_threadsafe(
            authority_deliver(wake.connection, payload), loop
        ).result(10)
        receipts.append(receipt)
        return receipt

    monkeypatch.setattr(mailbox, "authority_delivery", rpc)

    def deliver(home, sid, message, **kwargs):
        calls.append((kwargs["delivery_id"], message))
        return mailbox.deliver_to_session(home, sid, message, **kwargs)

    from tui_gateway import session_wake

    advance = session_wake._advance_cursor

    def crash_before_cursor(*args, **kwargs):
        raise SimulatedCrash(
            "synthetic crash after deliver returned, before cursor CAS"
        )

    # D-SW-10: deliver has returned, so the watcher can persist its own receipt.
    with monkeypatch.context() as crash:
        crash.setattr(session_wake, "_advance_cursor", crash_before_cursor)
        with pytest.raises(SimulatedCrash, match="before cursor CAS"):
            await asyncio.to_thread(
                tick, profile_home=wake.home, boards=[board], deliver=deliver
            )
    assert session_wake._advance_cursor is advance
    assert len(receipts) == 1
    await finish(wake, receipts[0])
    assert subs(board, task)[0]["last_event_id"] == before
    prefix_id = expected_id(board, task, wake.sid, events)
    assert mailbox.read_delivery_result(wake.home, prefix_id)["admission_id"]

    conn = kbc.connect(board=board)
    try:
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET title = ? WHERE id = ?", ("renamed", task))
            if change == "new-event":
                kb._append_event(conn, task, "status", {"status": "ready"})
        _, pending = notify.unseen_events_for_sub(
            conn, task_id=task, platform="tui", chat_id=wake.sid
        )
    finally:
        conn.close()

    await asyncio.to_thread(
        tick, profile_home=wake.home, boards=[board], deliver=deliver
    )
    for receipt in receipts:
        await finish(wake, receipt)
    assert subs(board, task)[0]["last_event_id"] == pending[-1].id
    texts = [row["payload"]["text"] for _, row in wake.executed]
    assert sum("completed witness" in text for text in texts) == 1
    if change == "new-event":
        assert len(texts) == 2  # one old prefix turn and one NEW suffix turn
        assert sum("ready" in text for text in texts) == 1
        assert len(calls) == 2
        assert calls[-1][0] == expected_id(
            board, task, wake.sid, pending[len(events) :]
        )
        assert "completed witness" not in calls[-1][1]
    else:
        assert len(texts) == len(calls) == 1
    assert (
        await asyncio.to_thread(
            tick, profile_home=wake.home, boards=[board], deliver=deliver
        )
        == []
    )


@pytest.mark.parametrize(
    "reason", ["invalid_params", "admission_conflict", "unknown_execution"]
)
def test_sw13_other_refusals_advance_without_unsubscribing(
    local, board, reason, caplog
):
    task, _, events = subscribe(board, local.sid)
    calls = []

    def deliver(*args, **kwargs):
        calls.append(kwargs["delivery_id"])
        raise AuthorityRefusal(reason)

    with caplog.at_level(logging.INFO, logger="tui_gateway.session_wake"):
        tick(profile_home=local.home, boards=[board], deliver=deliver)
    assert len(subs(board, task)) == 1
    assert subs(board, task)[0]["last_event_id"] == events[-1].id
    assert any(reason in record.getMessage() for record in caplog.records)
    assert tick(profile_home=local.home, boards=[board], deliver=deliver) == []
    assert len(calls) == 1


def test_sw13_existing_receipt_advances_without_resending(local, board, monkeypatch):
    task, _, events = subscribe(board, local.sid)
    key = expected_id(board, task, local.sid, events)
    from tui_gateway import session_wake

    calls = []

    def deliver(*args, **kwargs):
        calls.append(kwargs["delivery_id"])
        return {"status": "settled", "admission_id": "admitted-prefix"}

    def crash_before_cursor(*args, **kwargs):
        raise SimulatedCrash("synthetic crash before cursor CAS")

    # Real tick returns from deliver, then crashes before claiming. No mailbox
    # receipt is faked: this specifically exercises the watcher's own receipt.
    with monkeypatch.context() as crash:
        crash.setattr(session_wake, "_advance_cursor", crash_before_cursor)
        with pytest.raises(SimulatedCrash, match="before cursor CAS"):
            tick(profile_home=local.home, boards=[board], deliver=deliver)
    assert calls == [key]
    tick(profile_home=local.home, boards=[board], deliver=deliver)
    assert calls == [key]
    assert subs(board, task)[0]["last_event_id"] == events[-1].id
    assert len(subs(board, task)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("category", ["result", "diagnostic"])
async def test_sw7_producer_category_reaches_receipt_and_turn(native_wake, category):
    from gateway.session_bot import deliver

    wake = native_wake
    receipt = await deliver(
        wake.connection,
        {**params(wake), "source": "cron", "notification_category": category},
    )
    await finish(wake, receipt)
    assert len(wake.observations) == 1
    record = mailbox.read_delivery_result(wake.home, "a" * 64)
    assert record is not None
    assert record["notification_category"] == category
    assert (
        wake.observations[0]["persist_user_display_metadata"]["notification_category"]
        == category
    )


def test_sw10_loaded_during_scan_is_rechecked_before_admission(
    local, board, monkeypatch
):
    task, before, _ = subscribe(board, local.sid)
    loaded = set()
    original = notify.unseen_events_for_sub
    scans = []
    calls = []

    def unseen(*args, **kwargs):
        result = original(*args, **kwargs)
        scans.append(True)
        loaded.add(local.sid)
        return result

    def deliver(*args, **kwargs):
        calls.append(kwargs["delivery_id"])
        return {"status": "queued"}

    monkeypatch.setattr(notify, "unseen_events_for_sub", unseen)
    tick(
        profile_home=local.home,
        boards=[board],
        loaded_session_ids=loaded,
        deliver=deliver,
    )
    assert scans and local.sid in loaded
    assert calls == []
    assert subs(board, task)[0]["last_event_id"] == before


def test_sw11_failed_cas_is_logged_without_throwing_or_retry(local, board, caplog):
    from tui_gateway.session_notifications import _KANBAN_NOTIFY_KINDS

    task, _, events = subscribe(board, local.sid)
    calls = []

    def deliver(*args, **kwargs):
        calls.append(kwargs["delivery_id"])
        conn = kbc.connect(board=board)
        try:
            _, _, claimed = notify.claim_unseen_events_for_sub(
                conn,
                kinds=_KANBAN_NOTIFY_KINDS,
                task_id=task,
                platform="tui",
                chat_id=local.sid,
                thread_id="",
            )
            assert [event.id for event in claimed] == [event.id for event in events]
        finally:
            conn.close()
        return {"status": "queued"}

    with caplog.at_level(logging.DEBUG, logger="tui_gateway.session_wake"):
        tick(profile_home=local.home, boards=[board], deliver=deliver)
    assert subs(board, task)[0]["last_event_id"] == events[-1].id
    assert tick(profile_home=local.home, boards=[board], deliver=deliver) == []
    assert len(calls) == 1
    # The exact wording is not API; loss of the atomic claim must be observable.
    assert any(
        any(
            word in record.getMessage().lower()
            for word in ("cas", "race", "claim", "cursor")
        )
        for record in caplog.records
    )


@pytest.mark.parametrize(
    "extra", [{"source": "kanban"}, {"session_id": "non-bot-chat"}]
)
def test_sw3_relay_rejects_internal_producer_parameters(tmp_path, monkeypatch, extra):
    import tui_gateway.server as srv

    home = tmp_path / ".hermes"
    target = home / "profiles" / "ops"
    target.mkdir(parents=True)
    (target / "config.yaml").write_text("{}\n")
    monkeypatch.setenv("HERMES_HOME", str(home))
    calls = []

    def authority(home, payload):
        calls.append((home, payload))
        return {"status": "queued", "delivery_id": payload["id"]}

    monkeypatch.setattr(mailbox, "authority_delivery", authority)
    response = srv._methods["bot_relay.deliver"](
        1, {"id": "e" * 32, "profile": "ops", "message": "relay witness", **extra}
    )
    assert "error" in response
    assert calls == []
