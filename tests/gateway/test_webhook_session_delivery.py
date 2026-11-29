"""Session-wake PR3 contracts (SW-30..36); PR1 ingress is an injected boundary.

SW-34/35 are publication/architecture constraints: the direct-delivery tests
prove no independent webhook agent run; PR prose is reviewed outside pytest.
"""

import hashlib
import hmac
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from multidict import CIMultiDict

from gateway.config import PlatformConfig
from gateway.platforms.webhook import WebhookAdapter, _header_delivery_id
from tools import bot_live_delivery


SECRET = "synthetic-session-webhook-secret"


def route(**overrides):
    return {"secret": SECRET, "signature": "github", "deliver": "session",
            "deliver_extra": {"session_id": "existing-local-session"},
            "prompt": "Review {title}", **overrides}


def adapter_for(config):
    return WebhookAdapter(PlatformConfig(enabled=True, extra={
        "host": "127.0.0.1", "port": 0, "routes": {"review-é": config}}))


def canonical_id(provider_id):
    return hashlib.sha256(json.dumps(
        ["webhook", "review-é", provider_id], separators=(",", ":"),
        ensure_ascii=False).encode()).hexdigest()


@pytest.fixture
def ingress(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    calls = []
    turns = {}

    def deliver(profile_home, session_id, message, *, delivery_id,
                notification_category="result", source):
        calls.append((Path(profile_home).resolve(), session_id, message,
                      delivery_id, notification_category, source))
        turns.setdefault(delivery_id, (session_id, message))
        return {"status": "settled", "delivery_id": delivery_id}

    monkeypatch.setattr(bot_live_delivery, "deliver_to_session", deliver, raising=False)
    return calls, turns, tmp_path


async def post(config, ingress, *, repeats=1):
    adapter = adapter_for(config)
    # A wrong agent-mode branch is observed, not allowed to start a real agent.
    adapter._admit_agent_run = AsyncMock(return_value="accepted")
    app = web.Application()
    app.router.add_post("/webhooks/{route_name}", adapter._handle_webhook)
    body = json.dumps({"title": "synthetic change"}).encode()
    headers = {"Content-Type": "application/json", "X-GitHub-Delivery": "delivery-é",
               "X-Hub-Signature-256": "sha256=" + hmac.new(
                   SECRET.encode(), body, hashlib.sha256).hexdigest()}
    responses = []
    async with TestClient(TestServer(app)) as client:
        for _ in range(repeats):
            response = await client.post("/webhooks/review-é", data=body, headers=headers)
            responses.append((response.status, await response.json()))
    return adapter, responses


@pytest.mark.parametrize("direct_flag", [False, True])
@pytest.mark.asyncio
async def test_sw30_sw34_sw35_sw36_static_session_bypasses_agent(ingress, direct_flag):
    adapter, responses = await post(route(deliver_only=direct_flag), ingress)
    calls, _, home = ingress
    assert len(calls) == 1, "session route must call the PR1 ingress, not create a webhook run"
    assert calls[0][0:2] == (home.resolve(), "existing-local-session")
    assert "Review synthetic change" in calls[0][2]
    assert calls[0][3:] == (canonical_id("delivery-é"), "result", "webhook")
    adapter._admit_agent_run.assert_not_awaited()
    assert responses[0][0] == 200


@pytest.mark.asyncio
async def test_sw31_signed_post_retry_e2e_one_session_turn(ingress):
    adapter, responses = await post(route(), ingress, repeats=2)
    calls, turns, _ = ingress
    assert len(turns) == 1, "signed POST must reach the existing-session boundary"
    assert all(call[3] == canonical_id("delivery-é") for call in calls)
    assert next(iter(turns.values()))[0] == "existing-local-session"
    assert all(status == 200 for status, _ in responses)
    adapter._admit_agent_run.assert_not_awaited()


@pytest.mark.parametrize("headers,expected", [
    ({"X-Gitlab-Event-UUID": "gl", "svix-id": "svix"}, "gl"),
    ({"X-GitHub-Delivery": "gh", "X-Gitlab-Event-UUID": "gl"}, "gh"),
    ({"svix-id": "svix", "webhook-id": "generic"}, "svix"),
    ({"webhook-id": "generic"}, "generic"),
])
def test_sw31_header_priority(headers, expected):
    assert _header_delivery_id(CIMultiDict(headers)) == expected


@pytest.mark.parametrize("overrides", [
    {"deliver_extra": {}},
    {"deliver_extra": {"session_id": ""}},
    {"secret": "INSECURE_NO_AUTH"},
    {"cron_job": "existing-job"},
])
def test_sw32_sw36_invalid_session_route_rejected_at_load(overrides):
    config = route(**overrides)
    with pytest.raises(ValueError):
        adapter_for(config)._validate_route("review-é", config)


@pytest.mark.parametrize("secret", [None, "", "   ", 7])
def test_sw32_control_unusable_secret_rejected(secret):
    config = route(secret=secret)
    with pytest.raises(ValueError):
        adapter_for(config)._validate_route("review-é", config)


@pytest.mark.parametrize("stdout", ["filtered synthetic event", "\n\n  padded body  \n\n"],
                         ids=["plain-text", "padded-text"])
@pytest.mark.asyncio
async def test_sw33_script_output_is_framed_session_message(ingress, tmp_path, stdout):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    script = scripts / "filter.py"
    script.write_text(f"print({stdout!r})\n", encoding="utf-8")
    adapter, _ = await post(route(script=str(script)), ingress)
    calls, _, _ = ingress
    assert len(calls) == 1
    assert calls[0][2] == (
        '[webhook "review-é" — automated event, not the user. '
        'Review it and act on anything that needs action.]\n\n' + stdout.strip()
    )
    assert "automated event, not the user" in calls[0][2]
    assert "Review synthetic change" not in calls[0][2]
    adapter._admit_agent_run.assert_not_awaited()


@pytest.mark.parametrize("stdout", ["", "[1, 2]", "42", '"just a string"'],
                         ids=["empty", "array", "number", "string"])
@pytest.mark.asyncio
async def test_sw33_control_empty_script_suppresses_delivery(ingress, tmp_path, stdout):
    """SW-31/33: empty or non-object JSON output must not wake a session."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    script = scripts / "filter.py"
    script.write_text(f"print({stdout!r})\n", encoding="utf-8")
    adapter, responses = await post(route(script=str(script)), ingress)
    assert ingress[0] == []
    assert ingress[1] == {}
    adapter._admit_agent_run.assert_not_awaited()
    assert responses[0][0] == 200
    assert responses[0][1]["status"] == "ignored"
    assert responses[0][1]["reason"] == "script"


@pytest.mark.parametrize("stdout", [
    '{\n  "z": 2, "title" : "literal é",\n  "a": 1\n}',
    '{\n  "script_output" : "not the whole message", "z": 2,\n  "a": 1\n}',
], ids=["json-object", "json-with-script-output"])
@pytest.mark.asyncio
async def test_sw33_dsw14_literal_json_stdout_is_framed(ingress, tmp_path, stdout):
    """D-SW-14.1 preserves JSON spelling, order and whitespace inside SW-8."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    script = scripts / "filter.py"
    script.write_text(f"print({stdout!r})\n", encoding="utf-8")

    adapter, responses = await post(route(script=str(script)), ingress)

    calls, _, _ = ingress
    assert len(calls) == 1, "script stdout must reach the existing-session ingress"
    assert calls[0][2] == (
        '[webhook "review-é" — automated event, not the user. '
        'Review it and act on anything that needs action.]\n\n' + stdout
    )
    assert responses[0][0] == 200
    adapter._admit_agent_run.assert_not_awaited()
