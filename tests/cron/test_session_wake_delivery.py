"""PR2 producer contracts, SW-20..25 (spec 9f863878).

The PR1 ingress is deliberately injected, not implemented here. Producer E2Es
exercise real target resolution/preflight/dispatch up to that ingress boundary.
Existing Bot Chat fixtures remain regression controls in their original file.
"""
import hashlib
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from cron import job_args
from cron import scheduler_delivery as delivery
from cron.scheduler_preflight import _preflight_check_delivery
from gateway.session_context import clear_session_vars, set_session_vars
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.sessions import create_session
from tools import bot_live_delivery as mailbox


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.delenv("_HERMES_CRON_EXTERNAL_WORKER", raising=False)
    with StoreHolder(tmp_path / "state.db") as db:
        create_session(db, "local-target", source="tui")
    return tmp_path


def job(**values):
    return dict(id="digest-é", name="Daily digest", _bot_chat_run_id="execution-1",
                deliver="session:local-target", **values)


def expected_id(home, item, session_id="local-target"):
    parts = ["cron", str(home.resolve()), item["id"], item["_bot_chat_run_id"], session_id]
    return hashlib.sha256(json.dumps(parts, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


@pytest.mark.parametrize("token, expected", [
    ("session:local-target", "local-target"), ("session:local-é", "local-é"),
    ("session:", None), ("origin", None), ("bot-chat", None),
    ("telegram:123", None), ("session-other:123", None),
])
def test_sw20_sw25_token_parser(token, expected):
    assert delivery.parse_session_deliver_token(token) == expected


def test_sw20_preflight_accepts_owned_session_without_gateway_credentials(home):
    assert _preflight_check_delivery(job()) is None


def test_sw23_preflight_rejects_foreign_session_and_names_token(home, tmp_path):
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    with StoreHolder(foreign / "state.db") as db:
        create_session(db, "local-foreign", source="tui")
    reason = _preflight_check_delivery({"id": "j", "deliver": "session:local-foreign"})
    assert reason and "session:local-foreign" in reason


@pytest.mark.parametrize("status", ["queued", "claimed", "settled", "failed", "cancelled", "ambiguous"])
def test_sw21_sw25_canonical_id_and_receipt(home, status):
    item = job()
    calls = []

    def admit(profile_home, session_id, message, *, delivery_id, notification_category, source):
        calls.append((Path(profile_home).resolve(), session_id, message, delivery_id, notification_category, source))
        return dict(status=status, delivery_id=delivery_id, message=message)

    receipt = delivery.deliver_to_session_target(item, "the report", "local-target", deliver=admit)
    assert receipt["status"] == status
    assert receipt["delivery_id"] == expected_id(home, item)
    assert item["_session_delivery_receipts"]["local-target"] == receipt
    assert calls == [(home.resolve(), "local-target", delivery.bot_chat_message(item, "the report"),
                      expected_id(home, item), "result", "cron")]


def test_sw21_default_ingress_and_stable_retry_id(home, monkeypatch):
    seen = []

    def admit(profile_home, session_id, message, *, delivery_id, notification_category, source):
        seen.append(delivery_id)
        return dict(status="queued", delivery_id=delivery_id, message=message)

    monkeypatch.setattr(mailbox, "deliver_to_session", admit, raising=False)
    item = job()
    delivery.deliver_to_session_target(item, "report", "local-target")
    delivery.deliver_to_session_target(item, "report", "local-target")
    assert seen and set(seen) == {expected_id(home, item)}
    other = job()
    other["_bot_chat_run_id"] = "execution-2"
    delivery.deliver_to_session_target(other, "report", "local-target")
    assert seen[-1] == expected_id(home, other) != seen[0]


def test_sw21_authority_unavailable_defers_same_identity(home, monkeypatch):
    from cron import bot_chat_legacy

    def unavailable(profile_home, session_id, message, *, delivery_id, notification_category, source):
        raise mailbox.PreDialError("profile authority is not ready")

    deferred = Mock()
    monkeypatch.setattr(bot_chat_legacy, "defer", deferred)
    item = job()
    receipt = delivery.deliver_to_session_target(item, "report", "local-target", deliver=unavailable)
    assert receipt["status"] == "queued"
    assert receipt["delivery_id"] == expected_id(home, item)
    assert item["_session_delivery_receipts"]["local-target"] == receipt
    deferred.assert_called_once()
    assert deferred.call_args.args[0] == expected_id(home, item)


def test_sw23_runtime_profile_mismatch_is_final_not_deferred(home, monkeypatch):
    from cron import bot_chat_legacy

    deferred = Mock()
    monkeypatch.setattr(bot_chat_legacy, "defer", deferred)

    def refuse(profile_home, session_id, message, *, delivery_id, notification_category, source):
        return dict(status="failed", reason="profile_mismatch", delivery_id=delivery_id, message=message)

    item = job()
    receipt = delivery.deliver_to_session_target(item, "report", "local-foreign", deliver=refuse)
    assert receipt["status"] == "failed"
    assert receipt["reason"] == "profile_mismatch"
    assert item["_session_delivery_receipts"]["local-foreign"] == receipt
    deferred.assert_not_called()


def test_sw21_deferred_payload_keeps_session_destination_until_drain(home, monkeypatch):
    from cron.bot_chat_legacy import drain_legacy_pending

    def unavailable(profile_home, session_id, message, *, delivery_id, notification_category, source):
        raise mailbox.PreDialError("profile authority is not ready")

    item = job()
    delivery.deliver_to_session_target(item, "parked report", "local-target", deliver=unavailable)
    admitted = []

    def admit(profile_home, session_id, message, *, delivery_id, notification_category, source):
        admitted.append((session_id, delivery_id, message))
        return dict(status="queued", delivery_id=delivery_id, message=message)

    monkeypatch.setattr(mailbox, "deliver_to_session", admit, raising=False)
    monkeypatch.setattr(mailbox, "deliver_to_live_owner", Mock(side_effect=AssertionError("not Bot Chat")))
    drain_legacy_pending()
    drain_legacy_pending()
    assert admitted == [("local-target", expected_id(home, item), delivery.bot_chat_message(item, "parked report"))]


@pytest.fixture
def job_store(home, monkeypatch):
    from cron import jobs
    from tools import cronjob_tools

    for name, value in (("HERMES_DIR", home), ("CRON_DIR", home / "cron"),
                        ("JOBS_FILE", home / "cron" / "jobs.json"), ("OUTPUT_DIR", home / "cron" / "output")):
        monkeypatch.setattr(jobs, name, value)
    monkeypatch.setattr(cronjob_tools, "_gateway_liveness_notice", lambda **k: {})
    return jobs, cronjob_tools


def test_sw23_create_rejects_missing_session_before_persisting(job_store):
    jobs, tool = job_store
    result = json.loads(tool.cronjob(action="create", prompt="Daily report", schedule="every 1h",
                                     deliver="session:local-foreign"))
    assert result.get("success") is False, result
    assert "session:local-foreign" in result.get("error", "")
    assert jobs.list_jobs() == []


@pytest.mark.parametrize("origin", [False], ids=["explicit"])
def test_sw20_sw22_producer_e2e_dispatches_one_turn(home, monkeypatch, origin):
    """Real PR2 dispatch; the absent PR1 authority is a strict ingress spy."""
    from gateway import config
    from cron import jobs

    monkeypatch.setattr(delivery._sched, "load_config", dict)
    monkeypatch.setattr(config, "load_gateway_config", lambda: None)
    monkeypatch.setattr(jobs, "update_job", lambda *a, **k: None)
    turns = []

    def admit(profile_home, session_id, message, *, delivery_id, notification_category, source):
        turns.append((Path(profile_home).resolve(), session_id, message, notification_category, source))
        return dict(status="settled", delivery_id=delivery_id, message=message)

    monkeypatch.setattr(mailbox, "deliver_to_session", admit, raising=False)
    item = job()

    assert _preflight_check_delivery(item) is None
    assert delivery._deliver_result(item, "the report") is None
    assert len(turns) == 1
    assert turns[0] == (home.resolve(), "local-target", delivery.bot_chat_message(item, "the report"), "result", "cron")


@pytest.mark.parametrize("check", ["body", "keys"])
def test_sw21_sc21_1_persisted_receipt_is_minimal(job_store, home, monkeypatch, check):
    """SW-21 D-SW-16: queued session receipts do not persist the report."""
    from gateway import config
    jobs, tool = job_store
    result = json.loads(tool.cronjob(action="create", prompt="Daily report", schedule="every 1h",
                                     deliver="session:local-target"))
    assert result["success"]
    item = jobs.get_job(result["job_id"])
    body = "unique confidential report canary"
    monkeypatch.setattr(delivery._sched, "load_config", dict)
    monkeypatch.setattr(config, "load_gateway_config", lambda: None)
    monkeypatch.setattr(mailbox, "deliver_to_session", lambda home, sid, message, **kw: {
        "status": "queued", "delivery_id": kw["delivery_id"], "message": message,
        "reply": "reply canary", "session_id": sid, "profile_home": str(home),
    })
    assert delivery._deliver_result(item, body) is None
    saved_text = jobs.JOBS_FILE.read_text()
    saved = jobs.get_job(item["id"])["last_delivery_queued"]["session:local-target"]
    if check == "body":
        assert body not in saved_text
    else:
        assert set(saved) == {"delivery_id", "status"}


def test_sw22_sc22_2_local_origin_stays_note(home, monkeypatch):
    """SW-22 D-SW-16: local origin remains a note, not a session turn."""
    from gateway import config, session_cron
    monkeypatch.setattr(delivery._sched, "load_config", dict)
    monkeypatch.setattr(config, "load_gateway_config", lambda: None)
    local = Mock(return_value=None)
    session = Mock()
    monkeypatch.setattr(session_cron, "deliver_to_local_chat", local)
    monkeypatch.setattr(mailbox, "deliver_to_session", session)
    item = {"id": "local-job", "deliver": "origin", "origin": {
        "platform": "local", "chat_id": "local-target"}}
    assert delivery._deliver_result(item, "local report") is None
    local.assert_called_once()
    args, kwargs = local.call_args
    assert args[:2] == (home, "local-target")
    assert "local report" in args[2]
    assert kwargs == {"diagnostic": False}
    session.assert_not_called()


def test_sw22_control_legacy_job_without_origin_keeps_home_fallback(home, monkeypatch):
    monkeypatch.setenv("TELEGRAM_HOME_CHANNEL", "12345")
    item = {"id": "legacy", "deliver": "origin", "origin": None}
    before = dict(item)
    targets = delivery._resolve_delivery_targets(item)
    assert [(t["platform"], t["chat_id"]) for t in targets] == [("telegram", "12345")]
    assert item == before


def test_sw25_control_messaging_creator_keeps_thread(monkeypatch):
    monkeypatch.setenv("HERMES_CRON_AUTO_DELIVER_PLATFORM", "telegram")
    monkeypatch.setenv("HERMES_CRON_AUTO_DELIVER_CHAT_ID", "12345")
    monkeypatch.setenv("HERMES_CRON_AUTO_DELIVER_THREAD_ID", "17")
    tokens = set_session_vars(cron_session="1")
    try:
        assert job_args._resolve_cron_context_deliver("origin") == "telegram:12345:17"
    finally:
        clear_session_vars(tokens)


def test_sw24_failure_dispatch_uses_diagnostic_framing(home, monkeypatch):
    from gateway import config
    from cron import jobs

    monkeypatch.setattr(delivery._sched, "load_config", dict)
    monkeypatch.setattr(config, "load_gateway_config", lambda: None)
    monkeypatch.setattr(jobs, "update_job", lambda *a, **k: None)
    monkeypatch.setattr("gateway.warning_notifications.warning_notifications_enabled", lambda *a, **k: True)
    seen = []

    def admit(profile_home, session_id, message, *, delivery_id, notification_category, source):
        seen.append((message, notification_category, source))
        return dict(status="settled", delivery_id=delivery_id, message=message,
                    notification_category=notification_category)

    monkeypatch.setattr(mailbox, "deliver_to_session", admit, raising=False)
    item = job()
    assert delivery._deliver_result(item, "failure report", for_failure=True) is None
    assert seen == [(delivery.bot_chat_message(item, "failure report"), "diagnostic", "cron")]
    assert "not the user" in seen[0][0]
