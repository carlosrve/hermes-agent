"""Webhook filter scripts run under the Git-Bash-safe interpreter and log silent failures."""
import logging
import stat

import pytest

from gateway.platforms.webhook_filters import WebhookRouteProcessor
from tools.environments import local


def _filter_script(body: str):
    from hermes_constants import get_hermes_home
    scripts = get_hermes_home() / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    filt = scripts / "filter.sh"
    filt.write_text(body, encoding="utf-8")
    return filt


def _fake_bash(tmp_path, body: str):
    script = tmp_path / "fake-bash"
    script.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


@pytest.mark.platforms("linux")  # POSIX shebang fixture; the Windows half is the wine2e receipt
def test_shell_filter_runs_under_find_bash_interpreter(tmp_path, monkeypatch):
    """The .sh filter must be spawned through ``_find_bash()``, never a PATH/``which`` lookup (#116818)."""
    marker = tmp_path / "ran"
    fake = _fake_bash(tmp_path, f'touch "{marker}"\nprintf \'{{"ok": true}}\'\n')
    monkeypatch.setattr(local, "_find_bash", lambda: str(fake))
    filt = _filter_script("exit 99\n")  # would veto if run by a real bash

    accepted, transformed = WebhookRouteProcessor().run_route_script(str(filt), {"a": 1})

    assert marker.exists()
    assert accepted is True and transformed == {"ok": True}


@pytest.mark.platforms("linux")  # POSIX shebang fixture; the Windows half is the wine2e receipt
def test_silent_nonzero_exit_is_logged_as_warning(tmp_path, monkeypatch, caplog):
    """rc!=0 with no stdout AND no stderr is the interpreter-never-ran signature: WARNING, not INFO."""
    fake = _fake_bash(tmp_path, "exit 1\n")
    monkeypatch.setattr(local, "_find_bash", lambda: str(fake))
    filt = _filter_script("")

    with caplog.at_level(logging.INFO, logger="gateway.platforms.webhook_filters"):
        accepted, _ = WebhookRouteProcessor().run_route_script(str(filt), {})

    assert accepted is False
    silent = [r for r in caplog.records if "script ignored webhook path=filter.sh" in r.getMessage()]
    assert silent and silent[0].levelno == logging.WARNING


@pytest.fixture
def literal_json_script(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    script = scripts / "literal.py"
    stdout = '{\n  "script_output" : "not the whole message", "z": 2,\n  "a": 1\n}'
    script.write_text(f"print({stdout!r})\n", encoding="utf-8")
    return script, stdout


@pytest.mark.parametrize("stdout", ["[1, 2]", "42", '"just a string"'],
                         ids=["array", "number", "string"])
def test_sw31_nonobject_json_suppresses_script_output(monkeypatch, tmp_path, stdout):
    """SW-31: both runner APIs reject valid JSON that is not an object."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    script = scripts / "nonobject.py"
    script.write_text(f"print({stdout!r})\n", encoding="utf-8")
    processor = WebhookRouteProcessor()
    payload = {"original": True}

    result = processor.run_route_script_detailed(str(script), payload)

    assert result.keep is False
    assert result.payload is None
    assert result.stdout == ""
    assert processor.run_route_script(str(script), payload) == (False, None)
    assert payload == {"original": True}


def test_sw33_dsw14_control_legacy_runner_keeps_two_values(literal_json_script):
    script, _ = literal_json_script
    keep, payload = WebhookRouteProcessor().run_route_script(str(script), {"original": True})
    assert keep is True
    assert payload == {"script_output": "not the whole message", "z": 2, "a": 1}


def test_sw33_dsw14_detailed_runner_preserves_stdout(literal_json_script):
    script, stdout = literal_json_script
    processor = WebhookRouteProcessor()
    detailed = getattr(processor, "run_route_script_detailed", None)
    assert callable(detailed), "D-SW-14 requires a detailed result without rerunning the script"

    result = detailed(str(script), {"original": True})

    from gateway.platforms.webhook_filters import RouteScriptResult

    assert isinstance(result, RouteScriptResult)
    assert result == (True, {"script_output": "not the whole message", "z": 2, "a": 1}, stdout)
    assert result.keep is True
    assert result.payload == {"script_output": "not the whole message", "z": 2, "a": 1}
    assert result.stdout == stdout
