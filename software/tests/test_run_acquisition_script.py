"""scripts/run_acquisition.py: what it does when the service refuses, forgets the job, or is on another computer."""

import importlib.util
import sys
import types
from pathlib import Path

import httpx
import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "run_acquisition.py"


@pytest.fixture()
def script(monkeypatch):
    spec = importlib.util.spec_from_file_location("run_acquisition_script", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "JOB_POLL_INTERVAL", 0.0)
    monkeypatch.delenv("SQUID_API_TOKEN", raising=False)
    return module


def _args(**changes):
    values = dict(
        yaml="/plans/a.yaml", method=None, wells=None, base_path=None, experiment_id=None, wait=True, timeout=None
    )
    values.update(host="127.0.0.1", port=8060, url=None, verbose=False)
    values.update(changes)
    return types.SimpleNamespace(**values)


def _response(status_code: int, payload: dict) -> httpx.Response:
    return httpx.Response(status_code, json=payload, request=httpx.Request("GET", "http://127.0.0.1:8060"))


def test_waiting_ends_when_the_service_no_longer_knows_the_job(script, monkeypatch, capsys):
    # Squid was restarted during the run: the new process answers 404 for the old job, every time
    accepted = {"job_id": "abc", "experiment_id": "e", "expected_image_count": 1, "output_dir": "/out"}
    unknown = {"error": {"category": "PROTOCOL", "code": 1001, "message": "Unknown job: abc"}}
    polls = []

    def get(url, **kwargs):
        polls.append(url)
        if len(polls) > 5:
            raise AssertionError("still asking for a job the service does not know")
        return _response(404, unknown)

    monkeypatch.setattr(script.httpx, "post", lambda url, **kwargs: _response(202, accepted))
    monkeypatch.setattr(script.httpx, "get", get)

    assert script.start_and_wait(_args()) == 1
    assert "Unknown job: abc" in capsys.readouterr().out


def test_a_refused_start_ends_the_script_with_its_failure_when_it_opened_the_window(script, monkeypatch, tmp_path):
    # Without --wait the script stays for as long as the window it opened. After a refused start it stayed too,
    # said the acquisition was running, and its failure was never handed to whoever called it.
    plan = tmp_path / "a.yaml"
    plan.write_text("acquisition: {}\n")
    window = types.SimpleNamespace(pid=1, terminated=False, waited_for_it_to_close=False)

    def wait(timeout=None):
        if timeout is None:
            window.waited_for_it_to_close = True

    window.wait = wait
    window.terminate = lambda: setattr(window, "terminated", True)
    monkeypatch.setattr(script, "launch_gui", lambda **kwargs: window)
    monkeypatch.setattr(script, "wait_for_server", lambda *args, **kwargs: True)
    monkeypatch.setattr(script, "start_and_wait", lambda args: 1)
    monkeypatch.setattr(script.httpx, "get", lambda *a, **k: (_ for _ in ()).throw(httpx.ConnectError("gone")))
    monkeypatch.setattr(script.signal, "signal", lambda *a: None)
    monkeypatch.setattr(sys, "argv", ["run_acquisition.py", "--yaml", str(plan), "--simulation"])

    with pytest.raises(SystemExit) as ended:
        script.main()

    assert ended.value.code == 1 and window.terminated and not window.waited_for_it_to_close


def test_the_service_can_be_named_by_a_whole_address(script):
    assert script.service_url(_args()) == "http://127.0.0.1:8060"
    assert script.service_url(_args(url="https://squid.lab.example/")) == "https://squid.lab.example"


@pytest.mark.parametrize(
    "address, warned",
    [
        ("http://127.0.0.1:8060", False),
        ("http://localhost:8060", False),
        ("https://squid.lab.example", False),
        ("http://192.168.1.100:8060", True),
    ],
)
def test_a_token_sent_unencrypted_to_another_computer_is_warned_about(script, monkeypatch, address, warned):
    monkeypatch.setenv("SQUID_API_TOKEN", "s3cret")
    warning = script.unencrypted_token_warning(address)
    assert (warning is not None) is warned
    assert warning is None or "s3cret" not in warning


def test_no_warning_without_a_token(script):
    assert script.unencrypted_token_warning("http://192.168.1.100:8060") is None
