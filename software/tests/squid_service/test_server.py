import socket
import time

import httpx

from squid_service.config import ServiceConfig
from squid_service.rest.app import create_app
from squid_service.rest.server import CoreServiceServer


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_server_start_serve_stop():
    # /v1/healthz touches neither service nor hardware, a bare object suffices
    app = create_app(service=object(), config=ServiceConfig())
    port = _free_port()
    server = CoreServiceServer(app, "127.0.0.1", port)
    server.start()
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                r = httpx.get(f"http://127.0.0.1:{port}/v1/healthz", timeout=1.0)
                if r.status_code == 200:
                    break
            except httpx.TransportError:
                time.sleep(0.1)
        assert r.json() == {"alive": True}
        assert server.is_running()
    finally:
        server.stop()
    assert not server.is_running()


def test_start_returns_once_the_server_answers():
    server = CoreServiceServer(create_app(service=object(), config=ServiceConfig()), "127.0.0.1", _free_port())
    server.start()
    try:
        port = server._config.port
        assert httpx.get(f"http://127.0.0.1:{port}/v1/healthz", timeout=2.0).json() == {"alive": True}
    finally:
        server.stop()


def test_start_says_so_when_the_port_is_taken():
    # The server used to say it was up, and the headless program then ran on with the hardware open and no API
    import pytest

    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        server = CoreServiceServer(
            create_app(service=object(), config=ServiceConfig()), "127.0.0.1", taken.getsockname()[1]
        )
        with pytest.raises(RuntimeError, match="did not start"):
            server.start()
        assert not server.is_running()


def test_stop_ends_the_server_while_a_client_still_listens_for_events():
    # A scheduler keeps the event stream open for as long as it runs. The server waited for it to close, stop()
    # gave up after 5 s and said "stopped" with the server still alive.
    import threading
    import types

    from squid_service.events import EventBus
    from squid_service.state import InstrumentState

    service = types.SimpleNamespace(events=EventBus(), state=InstrumentState.INITIALIZED)
    port = _free_port()
    server = CoreServiceServer(create_app(service=service, config=ServiceConfig()), "127.0.0.1", port)
    server.start()
    first_message = threading.Event()

    def listen():
        try:
            with httpx.stream("GET", f"http://127.0.0.1:{port}/v1/events", timeout=30.0) as response:
                for _ in response.iter_lines():
                    first_message.set()
        except httpx.HTTPError:
            pass  # the server went away, as it should

    listener = threading.Thread(target=listen, daemon=True)
    listener.start()
    assert first_message.wait(timeout=10), "the event stream never started"

    server.stop()

    assert not server.is_running()
    listener.join(timeout=5)


def test_stop_ends_an_open_event_stream_itself_and_does_not_wait_to_cut_it(caplog):
    """The stream is told that the server stops, and ends: the client sees a whole answer, the stop does not wait
    out the time it gives open connections, and the log has no error for a stream that was cut."""
    import logging
    import threading
    import types

    from squid_service.events import EventBus
    from squid_service.rest.server import OPEN_CONNECTIONS_AT_STOP_S
    from squid_service.state import InstrumentState

    service = types.SimpleNamespace(events=EventBus(), state=InstrumentState.INITIALIZED)
    port = _free_port()
    server = CoreServiceServer(create_app(service=service, config=ServiceConfig()), "127.0.0.1", port)
    server.start()
    first_message = threading.Event()
    how_it_ended = []

    def listen():
        try:
            with httpx.stream("GET", f"http://127.0.0.1:{port}/v1/events", timeout=30.0) as response:
                for _ in response.iter_lines():
                    first_message.set()
            how_it_ended.append("the stream ended")
        except httpx.HTTPError as e:
            how_it_ended.append(f"cut: {e!r}")

    listener = threading.Thread(target=listen, daemon=True)
    listener.start()
    assert first_message.wait(timeout=10), "the event stream never started"

    # uvicorn's records are read at their own logger, wherever they go from there
    uvicorn_log = logging.getLogger("uvicorn.error")
    uvicorn_log.addHandler(caplog.handler)
    try:
        began = time.monotonic()
        server.stop()
        took = time.monotonic() - began
    finally:
        uvicorn_log.removeHandler(caplog.handler)

    listener.join(timeout=5)
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []
    assert not server.is_running()
    assert how_it_ended == ["the stream ended"]
    assert took < OPEN_CONNECTIONS_AT_STOP_S, f"stop() took {took:.1f} s: it waited to cut the stream"


def test_a_server_started_again_serves_event_streams_again():
    """The window stops and starts the server with its setting, in one process: what ended the streams at the stop
    must not end the next ones."""
    import threading
    import types

    from squid_service.events import EventBus
    from squid_service.state import InstrumentState

    bus = EventBus()
    service = types.SimpleNamespace(events=bus, state=InstrumentState.INITIALIZED)
    port = _free_port()
    server = CoreServiceServer(create_app(service=service, config=ServiceConfig()), "127.0.0.1", port)
    server.start()
    server.stop()
    server.start()
    seen = []
    got_the_event = threading.Event()

    def listen():
        try:
            with httpx.stream("GET", f"http://127.0.0.1:{port}/v1/events", timeout=30.0) as response:
                for line in response.iter_lines():
                    seen.append(line)
                    if line == "event: progress":
                        got_the_event.set()
        except httpx.HTTPError:
            pass

    listener = threading.Thread(target=listen, daemon=True)
    listener.start()
    try:
        deadline = time.monotonic() + 10
        while "event: session_started" not in seen and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(1.0)  # longer than the stream's look at "is the server stopping"
        bus.publish("progress", {"n": 1})
        assert got_the_event.wait(timeout=10), f"the stream of the server started again ended early: {seen}"
    finally:
        server.stop()
        listener.join(timeout=5)


def test_building_the_server_leaves_the_programs_log_files_open(tmp_path):
    """The session's log and a run's acquisition.log belong to the program, not to the web server. uvicorn's own
    logging set-up closes every log handler of the process; a closed handler opens its file again at the next line,
    and that fails for a run whose folder is gone."""
    import squid.logging

    run_log = squid.logging.add_file_handler(str(tmp_path / "run" / "acquisition.log"))
    try:
        assert run_log.stream is not None
        CoreServiceServer(create_app(service=object(), config=ServiceConfig()), "127.0.0.1", _free_port())
        assert run_log.stream is not None, "building the server closed the run's log file"
    finally:
        squid.logging.remove_handler(run_log)
