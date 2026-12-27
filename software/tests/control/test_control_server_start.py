"""The start of the control server: it has its port before it says that it runs."""

import socket
import threading
from types import SimpleNamespace

import pytest

from control.microscope_control_server import MicroscopeControlServer, send_command

HOST = "127.0.0.1"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((HOST, 0))
        return probe.getsockname()[1]


@pytest.fixture
def server():
    made = MicroscopeControlServer(SimpleNamespace(stage_homing_in_progress=False), host=HOST, port=free_port())
    yield made
    made.stop()


def answers(server: MicroscopeControlServer) -> bool:
    try:
        return send_command("ping", host=HOST, port=server.port, timeout=5.0).get("success") is True
    except OSError:
        return False


def server_threads() -> list:
    return [thread for thread in threading.enumerate() if thread.name == "MicroscopeControlServer"]


def test_a_started_server_answers_at_once(server):
    """start() returns with the port taken: a client that connects right after it is served."""
    server.start()
    assert server.is_running() and answers(server)


def test_a_port_that_a_different_program_has_fails_the_start(server):
    """The caller gets the error, and the server does not say that it runs. Before, the start returned with no
    error, is_running() was True and nothing listened: the window showed the server as on."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as other:
        other.bind((HOST, server.port))
        other.listen(1)
        with pytest.raises(OSError):
            server.start()
        assert not server.is_running()
        assert server_threads() == []
    server.start()  # the port is free now: a second try works
    assert server.is_running() and answers(server)


class TwoStartsLookTogether(MicroscopeControlServer):
    """A server whose two starts look at "does it run" at the same moment, before one of them goes on. That is the
    moment that start() must close: with no lock both starts see "no" and both start a server."""

    def __init__(self, *args, **kwargs) -> None:
        self._flag = False
        self._together = threading.Barrier(2)
        super().__init__(*args, **kwargs)

    @property
    def _running(self) -> bool:
        if threading.current_thread().name.startswith("start-"):
            try:
                self._together.wait(0.5)  # alone here (the other start waits for the lock): go on after the wait
            except threading.BrokenBarrierError:
                pass
        return self._flag

    @_running.setter
    def _running(self, value: bool) -> None:
        self._flag = value


def test_two_starts_at_the_same_moment_start_one_server(monkeypatch):
    """A menu entry on the GUI thread and a start from a different thread: one of them starts the server, and the
    other one finds it running. With no lock both took the port (on macOS both can have it for a moment, on Linux
    the second one fails), and before that both started a thread, both threads ended, and nothing listened."""
    server = TwoStartsLookTogether(SimpleNamespace(stage_homing_in_progress=False), host=HOST, port=free_port())
    took_the_port = []

    class CountedSocket(socket.socket):
        def bind(self, address):
            took_the_port.append(address)
            return super().bind(address)

    monkeypatch.setattr(socket, "socket", CountedSocket)
    errors = []

    def start():
        try:
            server.start()
        except Exception as error:  # noqa: BLE001  the test shows each one
            errors.append(error)

    threads = [threading.Thread(target=start, name=f"start-{n}") for n in range(2)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        assert errors == []
        assert took_the_port == [(HOST, server.port)]
        assert len(server_threads()) == 1
        assert server.is_running() and answers(server)
    finally:
        server.stop()


def test_a_stopped_server_can_start_again(server):
    server.start()
    server.stop()
    assert not server.is_running()
    server.start()
    assert server.is_running() and answers(server)
