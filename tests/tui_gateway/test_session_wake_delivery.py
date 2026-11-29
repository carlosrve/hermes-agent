"""Session-wake ingress contracts, independent of any viewer or live provider.

The authority and finite-consumer fixture are the repository's Bot Chat fixture.
The consumer is an execution witness, not a replacement admission/mailbox.
"""

import asyncio
from types import SimpleNamespace

import pytest
import pytest_asyncio

from gateway.session_contract import SessionActor
from gateway.session_finite import execute_finite_admission as native_execute
from tests.fixtures.storage_read import transcript_rows
from persistence.core.errors import AuthorityRefusal
from tools import bot_live_delivery as mailbox

pytest_plugins = ("tests.gateway.test_session_bot_retry",)


@pytest_asyncio.fixture
async def native_wake(wake, monkeypatch):
    """Keep native admission/turn/persistence; replace only the provider-facing agent runner."""
    from gateway import run
    from gateway.config import GatewayConfig

    monkeypatch.setattr(run, "_hermes_home", wake.home)
    runner = run.GatewayRunner(GatewayConfig())
    unused_store = runner.session_store
    runner.session_store = wake.authority.runner.session_store
    runner.adapters = wake.authority.runner.adapters
    runner.session_authority = wake.authority
    wake.authority.runner = runner
    observations = []

    async def model(**kwargs):
        from unittest.mock import MagicMock, patch
        from gateway.session_ingress import admission_author
        from run_agent import AIAgent
        from tests.agent.test_preflight_compression_cap_e2e import _stop_response

        observations.append({**kwargs, "turn_author": admission_author.get()})
        with (
            patch("agent.process_bootstrap.OpenAI"),
            patch("model_tools.get_tool_definitions", return_value=[]),
            patch("model_tools.check_toolset_requirements", return_value={}),
        ):
            agent = AIAgent(
                model="test/model",
                provider="custom",
                base_url="http://127.0.0.1:1/v1",
                api_key="test-key",
                enabled_toolsets=[],
                disabled_toolsets=[],
                quiet_mode=True,
                skip_memory=True,
                skip_context_files=True,
                persistence=wake.authority.persistence,
                session_id=kwargs["session_id"],
            )
        agent.client = MagicMock()
        response = _stop_response()
        response.choices[0].message.content = "wake answered"
        agent.client.chat.completions.create.return_value = response
        agent._cached_system_prompt = "You are helpful."
        agent._use_prompt_caching = False
        agent._disable_streaming = True
        try:
            return await asyncio.to_thread(
                agent.run_conversation,
                kwargs["message"],
                conversation_history=kwargs["history"],
                turn_author=admission_author.get(),
                **{
                    key: value
                    for key, value in kwargs.items()
                    if key.startswith("persist_user_")
                },
            )
        finally:
            agent.close()

    monkeypatch.setattr(runner, "_run_agent", model)
    monkeypatch.setattr(
        "gateway.session_finite.execute_finite_admission", native_execute
    )
    try:
        yield SimpleNamespace(**vars(wake), observations=observations)
    finally:
        unused_store.close_all_db_handles()


@pytest.mark.asyncio
async def test_sw1_s3_native_bot_chat_control_without_session_id(native_wake):
    """SW-1 regression: a Bot Chat without session_id still runs through native persistence."""
    from gateway.session_bot import deliver

    receipt = await deliver(
        native_wake.connection, dict(id="b" * 64, profile="default", message="control")
    )
    await finish(native_wake, receipt)
    rows = transcript_rows(native_wake.authority.persistence, native_wake.chat)
    assert [row["content"] for row in rows if row["role"] == "assistant"] == [
        "wake answered"
    ]
    assert len(native_wake.observations) == 1


@pytest_asyncio.fixture
async def send_to_wake(wake, monkeypatch):
    """Use the real Python producer and authority, replacing only the socket hop."""
    from gateway.session_bot import deliver

    loop = asyncio.get_running_loop()

    def rpc(home, payload):
        assert home == wake.home
        return asyncio.run_coroutine_threadsafe(
            deliver(wake.connection, payload), loop
        ).result(10)

    monkeypatch.setattr(mailbox, "authority_delivery", rpc)

    async def send(message="task completed", delivery_id="a" * 64, **kwargs):
        return await asyncio.to_thread(
            mailbox.deliver_to_session,
            wake.home,
            wake.sid,
            message,
            delivery_id=delivery_id,
            notification_category="diagnostic",
            source="kanban",
            **kwargs,
        )

    return send


@pytest_asyncio.fixture
async def wake(bot, monkeypatch):
    from gateway.session_local import create_local_session

    ref = create_local_session(
        bot.authority,
        bot.connection.actor,
        {
            "request_id": "wake-target",
            "source": "gui",
            "cwd": str(bot.home),
            "model": "fixture",
            "toolsets": [],
        },
    )
    # Durable local ownership survives unloading; no viewer is attached.
    bot.authority.sessions.pop(ref.session_id)
    executed = []

    async def execute(authority, target, row):
        executed.append((target.session_id, row))
        return "wake answered"

    monkeypatch.setattr("gateway.session_finite.execute_finite_admission", execute)
    yield SimpleNamespace(**vars(bot), sid=ref.session_id, executed=executed)


async def finish(wake, receipt):
    """Join the authority's existing admission future, never sleep/poll for a result."""
    future = wake.authority.waiters.get(receipt["admission_id"])
    if future is not None:
        await asyncio.wait_for(asyncio.shield(future), 10)
    tasks = tuple(getattr(wake.authority, "_bot_receipt_tasks", ()))
    if tasks:
        await asyncio.wait_for(asyncio.gather(*tasks), 10)


def params(wake, key="a" * 64, message="task completed"):
    return dict(
        id=key,
        profile="default",
        session_id=wake.sid,
        message=message,
        notification_category="diagnostic",
    )


@pytest.mark.asyncio
async def test_sw1_s1_cold_explicit_target_is_not_bot_chat(wake):
    """SW-1, SW-2, SW-4: explicit cold local targets execute once, not in Bot Chat."""
    from gateway.session_bot import deliver

    assert wake.authority.persistence.sessions.get(wake.sid) is not None
    assert wake.sid not in wake.authority.sessions
    first = await deliver(wake.connection, params(wake))
    await finish(wake, first)
    again = await deliver(wake.connection, params(wake))
    assert again["admission_id"] == first["admission_id"]
    assert [sid for sid, _row in wake.executed] == [wake.sid]
    assert (
        wake.authority.persistence.admissions.list(
            session_id=wake.chat, pending_only=False
        )
        == []
    )


def test_sw1_public_producer_passes_exact_target_without_owner_discovery(
    tmp_path, monkeypatch
):
    """SW-1: producers name a session, not a Bot Chat live-owner lease."""
    calls = []

    def rpc(home, payload):
        calls.append((home, payload))
        return {
            "status": "queued",
            "delivery_id": payload["id"],
            "session_id": payload["session_id"],
        }

    monkeypatch.setattr(mailbox, "authority_delivery", rpc)
    monkeypatch.setattr(
        mailbox,
        "find_canonical_live_owner",
        lambda *_a: pytest.fail("session wake must not discover Bot Chat"),
    )
    result = mailbox.deliver_to_session(
        tmp_path,
        "local-target",
        "completed",
        delivery_id="a" * 64,
        notification_category="diagnostic",
        source="kanban",
    )
    assert result["status"] == "queued"
    assert len(calls) == 1
    home, payload = calls[0]
    assert home == tmp_path.resolve()
    assert payload["session_id"] == "local-target"
    assert payload["id"] == "a" * 64
    assert payload["notification_category"] == "diagnostic"


@pytest.mark.asyncio
async def test_sw3_s4_foreign_actor_refused_without_any_admission(wake):
    """SW-3: a foreign-profile actor cannot submit into this home's explicit session."""
    from gateway.session_bot import deliver

    actor = SessionActor(
        wake.connection.actor.subject,
        "other-profile",
        wake.connection.actor.capabilities,
        "native",
    )
    foreign = SimpleNamespace(authority=wake.authority, actor=actor)
    # No source parameter: authorization must precede producer payload handling.
    request = {k: v for k, v in params(wake).items() if k != "source"}
    for _attempt in range(2):
        with pytest.raises(AuthorityRefusal) as refused:
            await deliver(foreign, request)
        assert refused.value.reason == "profile_mismatch"
    assert wake.executed == []
    assert (
        wake.authority.persistence.admissions.list(
            session_id=wake.sid, pending_only=False
        )
        == []
    )


@pytest.mark.asyncio
async def test_sw4_s5_missing_explicit_session_is_final_not_found(wake):
    """SW-4: an absent explicit target is not replaced by Bot Chat or retried as owner state."""
    from gateway.session_bot import deliver

    request = {**params(wake), "session_id": "inexistent-session"}
    for _attempt in range(2):
        with pytest.raises(AuthorityRefusal) as refused:
            await deliver(wake.connection, request)
        assert refused.value.reason == "not_found"
    assert wake.executed == []
    assert (
        wake.authority.persistence.admissions.list(
            session_id=wake.chat, pending_only=False
        )
        == []
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["session_busy", "queue_full"])
async def test_sw4_s6_owner_refusal_withdraws_pin_and_same_id_can_run(
    wake, monkeypatch, reason
):
    """SW-4, SW-5: owner-state refusal withdraws the pin; the identical delivery later runs once."""
    from gateway.session_bot import deliver

    original = wake.authority.admit_automation

    async def refuse(*_args, **_kwargs):
        raise AuthorityRefusal(reason)

    with monkeypatch.context() as patch:
        patch.setattr(wake.authority, "admit_automation", refuse)
        with pytest.raises(AuthorityRefusal) as refused:
            await deliver(wake.connection, params(wake))
        assert refused.value.reason == reason
    assert mailbox.read_delivery_result(wake.home, "a" * 64) is None
    assert wake.executed == []
    assert wake.authority.admit_automation == original
    first = await deliver(wake.connection, params(wake))
    await finish(wake, first)
    again = await deliver(wake.connection, params(wake))
    assert again["admission_id"] == first["admission_id"]
    assert [sid for sid, _row in wake.executed] == [wake.sid]


@pytest.mark.asyncio
async def test_sw5_s8_changed_payload_does_not_replace_original_turn(
    wake, send_to_wake
):
    """SW-5: a reused id with changed text is rejected without executing a second turn."""
    first = await send_to_wake()
    await finish(wake, first)
    with pytest.raises((AuthorityRefusal, ValueError)) as conflict:
        await send_to_wake(message="different payload")
    assert "delivery id already belongs to a different payload" in str(conflict.value)
    again = await send_to_wake()
    assert again["admission_id"] == first["admission_id"]
    assert [sid for sid, _row in wake.executed] == [wake.sid]


@pytest.mark.asyncio
async def test_sw6_s7_two_cold_slots_queue_third_but_loaded_target_runs(
    wake, monkeypatch
):
    """SW-6: two cold slots retain the third delivery; a loaded session bypasses the quota."""
    from gateway.session_bot import deliver
    from gateway.session_local import create_local_session

    cold = [wake.sid]
    loaded = None
    for name in ("cold-two", "cold-three", "loaded"):
        ref = create_local_session(
            wake.authority,
            wake.connection.actor,
            {
                "request_id": name,
                "source": "gui",
                "cwd": str(wake.home),
                "model": "fixture",
                "toolsets": [],
            },
        )
        if name == "loaded":
            loaded = ref.session_id
        else:
            cold.append(ref.session_id)
            wake.authority.sessions.pop(ref.session_id)
    release = asyncio.Event()
    started = {sid: asyncio.Event() for sid in [*cold, loaded]}
    executed = []

    async def held(authority, target, row):
        executed.append(target.session_id)
        started[target.session_id].set()
        await release.wait()
        return "answered"

    monkeypatch.setattr("gateway.session_finite.execute_finite_admission", held)
    receipts = []
    try:
        for index, sid in enumerate([*cold, loaded]):
            receipts.append(
                await deliver(
                    wake.connection,
                    {
                        **params(wake, key=str(index + 1) * 64),
                        "session_id": sid,
                    },
                )
            )
        await asyncio.wait_for(
            asyncio.gather(*(started[sid].wait() for sid in [*cold[:2], loaded])), 10
        )
        assert not started[cold[2]].is_set()
        pending = mailbox.read_delivery_result(wake.home, "3" * 64)
        assert pending["status"] == "queued"
        assert executed.count(loaded) == 1
    finally:
        release.set()
        for receipt in receipts:
            await finish(wake, receipt)
    assert sorted(executed) == sorted([*cold, loaded])


@pytest.mark.asyncio
async def test_sw8_untrusted_payload_is_framed_redacted_and_bounded(wake, send_to_wake):
    """SW-8: producer content is framed as automation, redacted before execution and size bounded."""
    from tests.cron.test_cron_delivery_redaction import FAKE_SECRET

    receipt = await send_to_wake(message="payload witness " + FAKE_SECRET)
    await finish(wake, receipt)
    assert len(wake.executed) == 1
    payload = wake.executed[0][1]["payload"]
    text = payload["text"]
    assert text.startswith('[kanban "')
    assert "automated event, not the user." in text
    assert "payload witness" in text
    assert FAKE_SECRET not in text
    oversized = "x" * (1024 * 1024 + 1)
    # A producer may truncate or refuse, but must never execute an over-limit payload.
    try:
        result = await send_to_wake(message=oversized, delivery_id="d" * 64)
    except (ValueError, AuthorityRefusal):
        assert len(wake.executed) == 1
    else:
        await finish(wake, result)
        assert len(wake.executed) == 2
        assert len(wake.executed[-1][1]["payload"]["text"]) <= 1024 * 1024


@pytest.mark.asyncio
async def test_sw9_logs_admission_duplicate_and_refusal_without_payload(
    wake, send_to_wake, caplog
):
    """SW-9: admission/replay/refusal are observable by ids and state, never by message content."""
    import logging

    body = "private-payload-witness-must-not-be-logged"
    with caplog.at_level(logging.INFO):
        receipt = await send_to_wake(message=body)
        await finish(wake, receipt)
        admission = list(caplog.records)
        caplog.clear()
        await send_to_wake(message=body)
        duplicate = list(caplog.records)
        caplog.clear()
        with pytest.raises((AuthorityRefusal, ValueError)):
            await send_to_wake(
                message="changed private-payload-witness-must-not-be-logged"
            )
        refusal = list(caplog.records)
    for records, states in (
        (admission, ("queued", "claimed", "settled", "admit")),
        (duplicate, ("duplicate",)),
        (refusal, ("refus", "conflict", "failed")),
    ):
        lines = [record.getMessage() for record in records]
        assert all(body not in line for line in lines)
        assert any(
            "kanban" in line
            and wake.sid in line
            and "a" * 64 in line
            and any(state in line for state in states)
            for line in lines
        )
