"""Run the REST app on uvicorn inside a daemon thread of the GUI process."""

import threading
import time
from typing import Optional

import uvicorn

import squid.logging

# How long start() waits for the server to answer, and how long the server gives open connections at stop() before
# it closes them. (An event stream ends itself at stop(): this is for a request still being answered.)
START_TIMEOUT_S = 10.0
OPEN_CONNECTIONS_AT_STOP_S = 3


class CoreServiceServer:
    def __init__(self, app, host: str, port: int):
        self._log = squid.logging.get_logger(self.__class__.__name__)
        self._config = uvicorn.Config(
            app,
            host=host,
            port=port,
            # The program's logging is Squid's. uvicorn's own set-up (logging.config.dictConfig) closes every log
            # handler of the process: the session's log and a run's acquisition.log. Without it uvicorn's warnings
            # and errors go to stderr as before, through Python's handler of last resort.
            log_config=None,
            log_level="warning",
            lifespan="off",
            # The application answers at most max_connections requests at one time, each further one with a fault
            # (rest/limits.py). This bounds what that cannot see, connections that are open and send nothing:
            # uvicorn answers 503 on any more.
            limit_concurrency=2 * app.state.config.max_connections,
            timeout_graceful_shutdown=OPEN_CONNECTIONS_AT_STOP_S,
        )
        self._server = uvicorn.Server(self._config)
        self._thread: Optional[threading.Thread] = None
        self._stopping = app.state.server_stopping  # read by the event streams (rest/sse.py)

    def start(self) -> None:
        """Start the server and return once it answers. Raises RuntimeError when it does not come up (the port is
        taken, the address is not this computer's): the thread has ended then, and nothing listens."""
        if self.is_running():
            return
        self._stopping.clear()
        self._server = uvicorn.Server(self._config)  # uvicorn servers are single-use
        self._thread = threading.Thread(target=self._server.run, daemon=True, name="SquidCoreService")
        self._thread.start()
        address = f"http://{self._config.host}:{self._config.port}"
        deadline = time.monotonic() + START_TIMEOUT_S
        while not self._server.started:
            if not self._thread.is_alive() or time.monotonic() > deadline:
                self._server.should_exit = True
                raise RuntimeError(f"The Core Service REST API did not start on {address} (is the port in use?)")
            time.sleep(0.01)
        self._log.info(f"Core service REST API on {address}")

    def stop(self) -> None:
        if not self.is_running():
            return
        self._stopping.set()
        self._server.should_exit = True
        self._thread.join(timeout=OPEN_CONNECTIONS_AT_STOP_S + 7.0)
        if self._thread.is_alive():
            self._log.error("Core service REST API did not stop: its thread is still running")
        else:
            self._log.info("Core service REST API stopped")

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()
