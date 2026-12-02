"""
TCP Control Server for Squid Microscope

This module provides a TCP socket server that runs inside the GUI process,
allowing external tools (like Claude Code via MCP) to control the microscope
while the GUI is running.

The server accepts JSON commands and returns JSON responses.
"""

import contextlib
import functools
import inspect
import itertools
import json
import math
import os
import queue
import re
import socket
import threading
import time
import traceback
from typing import Any, Callable, Dict, List, Optional, TypedDict, get_type_hints

import squid.logging
import squid.stage.utils
from control.core.acquisition_settings import apply_acquisition_settings, parse_wells
from control.core.agent_session import SESSION_COMMANDS, AgentSessionRefused, SessionState
from squid.stage.reservation import StageMotionRefused

import control._def  # Module import for runtime access to MCP-modifiable settings
import control.utils

# Qt imports for thread-safe GUI operations
try:
    from qtpy.QtCore import Q_ARG, Q_RETURN_ARG, QMetaObject, Qt, QTimer

    QT_AVAILABLE = True
except ImportError:
    QT_AVAILABLE = False


class AcquisitionResult(TypedDict):
    """Return type for run_acquisition_from_yaml command."""

    started: bool
    yaml_path: str
    widget_type: str
    region_count: int
    channels: List[str]
    nz: int
    nt: int
    total_fovs: int
    total_images: int
    experiment_id: str
    save_dir: str


try:
    from pydantic import Field
    from pydantic.fields import FieldInfo

    PYDANTIC_AVAILABLE = True
except ImportError:
    PYDANTIC_AVAILABLE = False
    FieldInfo = None

    # Fallback Field implementation when pydantic is not available
    def Field(
        default=...,
        description: str = "",
        ge: float = None,
        le: float = None,
        **kwargs,
    ):
        """Fallback Field function when pydantic is not installed."""
        return {"default": default, "description": description, "ge": ge, "le": le}


def _call_default(default):
    """The value a parameter takes when a call leaves it out, given its declared default: a Field()'s own default,
    or inspect.Parameter.empty when the parameter is required."""
    if PYDANTIC_AVAILABLE and isinstance(default, FieldInfo):
        return inspect.Parameter.empty if default.is_required() else default.get_default(call_default_factory=True)
    if not PYDANTIC_AVAILABLE and isinstance(default, dict):  # the fallback Field() above
        return inspect.Parameter.empty if default["default"] is ... else default["default"]
    return default


DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 5050
MAX_BUFFER_SIZE = 1 * 1024 * 1024  # 1 MB limit to prevent memory exhaustion
MAX_CONNECTIONS = 5  # Maximum concurrent client connections
# A move to or from the loading position lowers and raises a Z lift around its XY travel: well over a plain move
LOADING_POSITION_MOVE_TIMEOUT_S = 180.0
# Ids for those moves, so each command waits for its own (StageUtils.signal_position_move_finished)
_LOADING_MOVE_IDS = itertools.count(1)
_BURST_MAX_INTERVAL_MS = 60000  # acquire_burst: the longest time between two frames
_BURST_QUEUE_BYTES = 1 << 30  # acquire_burst: the most frame data that waits for the disk (about 96 frames of 10.6 MB)


class _BurstWriter:
    """Writes the frames of a burst in a second thread, so that a file write does not delay the next frame.

    It holds at most _BURST_QUEUE_BYTES of frames: when the disk is slower than the camera, write() waits and
    no frame is dropped. After the first write that fails, it writes no more files."""

    def __init__(self, tifffile) -> None:
        self._tifffile = tifffile
        self._queue: queue.Queue = queue.Queue()
        self._room = threading.Condition()
        self._waiting_bytes = 0
        self._error: Optional[Exception] = None
        self.saved = 0
        self._thread = threading.Thread(target=self._run, name="acquire-burst-writer", daemon=True)

    def __enter__(self) -> "_BurstWriter":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> bool:
        self.drain()
        return False

    def write(self, path: str, image) -> None:
        """Give one frame to the thread. Raises the error of an earlier write that failed."""
        with self._room:
            while (
                self._error is None and self._waiting_bytes and self._waiting_bytes + image.nbytes > _BURST_QUEUE_BYTES
            ):
                self._room.wait(0.1)
            if self._error is not None:
                raise self._error
            self._waiting_bytes += image.nbytes
        self._queue.put((path, image))

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            path, image = item
            try:
                if self._error is None:
                    self._tifffile.imwrite(path, image)
                    self.saved += 1
            except Exception as e:
                self._error = e
            finally:
                with self._room:
                    self._waiting_bytes -= image.nbytes
                    self._room.notify_all()

    def drain(self) -> int:
        """Wait until the thread wrote what it got, and end it. Returns the number of files. Safe to call again."""
        if self._thread.is_alive():
            self._queue.put(None)
            self._thread.join()
        return self.saved

    def finish(self) -> None:
        """drain(), then raise the error of a write that failed."""
        self.drain()
        if self._error is not None:
            raise self._error


def schema_method(func: Callable) -> Callable:
    """
    Decorator that marks a method as a schema-documented command.

    This decorator extracts parameter information from type hints and Field
    annotations to generate JSON schema for the command. This enables:
    - Automatic documentation generation
    - Parameter validation
    - MCP tool schema generation for AI agents

    Usage:
        @schema_method
        def my_command(
            self,
            param1: str = Field(..., description="Required string parameter"),
            param2: float = Field(0.0, description="Optional float", ge=0, le=100),
        ) -> Dict[str, Any]:
            ...

    A parameter the call leaves out gets its Field()'s default, and a required one left out is a TypeError naming
    it. (Python alone would hand the method the FieldInfo object itself.)
    """
    sig = inspect.signature(func)
    call_sig = sig.replace(parameters=[p.replace(default=_call_default(p.default)) for p in sig.parameters.values()])

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        bound = call_sig.bind(*args, **kwargs)
        bound.apply_defaults()
        return func(*bound.args, **bound.kwargs)

    # Extract schema information from function signature
    hints = get_type_hints(func) if hasattr(func, "__annotations__") else {}

    schema = {
        "name": func.__name__.replace("_cmd_", ""),
        "description": func.__doc__.strip().split("\n")[0] if func.__doc__ else "",
        "parameters": {},
        "required": [],
    }

    for param_name, param in sig.parameters.items():
        if param_name == "self":
            continue

        param_info = {"type": "string"}  # default type

        # Get type hint
        if param_name in hints:
            hint = hints[param_name]
            # Handle Optional types (Union[X, None])
            actual_type = hint
            if hasattr(hint, "__origin__"):
                import typing

                # Check for Optional (Union with None)
                if hint.__origin__ is typing.Union:
                    args = [a for a in hint.__args__ if a is not None]
                    if len(args) == 1:
                        actual_type = args[0]

            # Map Python types to JSON Schema types
            if actual_type == float:
                param_info["type"] = "number"
            elif actual_type == int:
                param_info["type"] = "integer"
            elif actual_type == bool:
                param_info["type"] = "boolean"
            elif actual_type == str:
                param_info["type"] = "string"
            elif hasattr(actual_type, "__origin__"):  # List, Dict, etc.
                if actual_type.__origin__ == list:
                    param_info["type"] = "array"
                    # Extract item type if available (e.g., List[str] -> items: {type: string})
                    if hasattr(actual_type, "__args__") and actual_type.__args__:
                        item_type = actual_type.__args__[0]
                        if item_type == str:
                            param_info["items"] = {"type": "string"}
                        elif item_type == int:
                            param_info["items"] = {"type": "integer"}
                        elif item_type == float:
                            param_info["items"] = {"type": "number"}
                        elif item_type == bool:
                            param_info["items"] = {"type": "boolean"}
                elif actual_type.__origin__ == dict:
                    param_info["type"] = "object"

        # Get Field information
        default = param.default
        if PYDANTIC_AVAILABLE and isinstance(default, FieldInfo):
            if default.description:
                param_info["description"] = default.description
            # Pydantic v2 stores constraints in metadata
            for meta in default.metadata:
                if hasattr(meta, "ge") and meta.ge is not None:
                    param_info["minimum"] = meta.ge
                if hasattr(meta, "le") and meta.le is not None:
                    param_info["maximum"] = meta.le
        elif isinstance(default, dict) and "description" in default:
            # Fallback Field dict
            if default.get("description"):
                param_info["description"] = default["description"]
            if default.get("ge") is not None:
                param_info["minimum"] = default["ge"]
            if default.get("le") is not None:
                param_info["maximum"] = default["le"]

        call_default = call_sig.parameters[param_name].default
        if call_default is inspect.Parameter.empty:
            schema["required"].append(param_name)
        elif call_default is not None:
            param_info["default"] = call_default

        schema["parameters"][param_name] = param_info

    wrapper._schema = schema
    return wrapper


# What a control-server move holds the stage-motion reservation as (Microscope.stage_motion)
TCP_STAGE_MOVE = "a stage move from the control server is running"

_ACQUISITION_NOT_STARTED = (
    "Acquisition did not start: the microcontroller stayed busy (home the stage or power-cycle the "
    "controller) or the run was aborted before its worker launched; see the microscope log."
)


class MicroscopeControlServer:
    """
    TCP server that exposes microscope control functions to external clients.

    Runs in a background thread within the GUI process, allowing external
    tools to send commands while the GUI remains responsive.

    The server uses a simple JSON-over-TCP protocol:
    - Client sends: {"command": "cmd_name", "params": {...}}
    - Server responds: {"success": true/false, "result": {...}} or {"error": "..."}

    Commands are automatically documented via the @schema_method decorator,
    which extracts parameter info from type hints and pydantic Field annotations.

    Example usage:
        server = MicroscopeControlServer(microscope, multipoint_controller=mpc)
        server.start()
        # ... server runs in background ...
        server.stop()

    Attributes:
        microscope: The Microscope instance to control.
        host: Server bind address (default: 127.0.0.1).
        port: Server port (default: 5050).
        multipoint_controller: Optional MultiPointController for acquisitions.
        scan_coordinates: Optional ScanCoordinates for well plate scanning.
        gui: Optional GUI reference for UI-specific operations.
    """

    def __init__(
        self,
        microscope,  # control.microscope.Microscope
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        multipoint_controller=None,  # Optional: GUI's multipoint controller for acquisitions
        scan_coordinates=None,  # Optional: GUI's scan coordinates
        gui=None,  # Optional: GUI reference for performance mode toggle
    ):
        self._log = squid.logging.get_logger(self.__class__.__name__)
        self.microscope = microscope
        self.host = host
        self.port = port
        self.multipoint_controller = multipoint_controller
        self.scan_coordinates = scan_coordinates
        self.gui = gui
        self._server_socket: Optional[socket.socket] = None
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._python_exec_enabled = False  # Disabled by default for security
        self._own_autofocus_controller = None  # autofocus with no window: made at the first use
        self._autofocus_lock = threading.Lock()
        self._connection_semaphore = threading.Semaphore(MAX_CONNECTIONS)
        self._burst_lock = threading.Lock()  # one acquire_burst at a time: they would share the camera

        # Auto-discover commands by finding all _cmd_* methods
        self._commands: Dict[str, Callable] = {}
        for name, method in inspect.getmembers(self, predicate=callable):
            if name.startswith("_cmd_"):
                command_name = name[len("_cmd_") :]
                self._commands[command_name] = method

    def start(self):
        """Start the control server in a background thread."""
        if self._running:
            self._log.warning("Control server is already running")
            return

        self._running = True
        self._thread = threading.Thread(target=self._run_server, daemon=True, name="MicroscopeControlServer")
        self._thread.start()
        self._log.info(f"Microscope control server started on {self.host}:{self.port}")

    def stop(self):
        """Stop the control server."""
        self._running = False
        if self._server_socket:
            try:
                self._server_socket.close()
            except Exception:
                pass  # Ignore errors during socket cleanup on shutdown
        if self._thread:
            self._thread.join(timeout=2.0)
        self._log.info("Microscope control server stopped")

    def is_running(self) -> bool:
        """Check if the control server is currently running."""
        return self._running

    def _run_server(self):
        """Main server loop - runs in background thread."""
        try:
            self._server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._server_socket.bind((self.host, self.port))
            self._server_socket.listen(5)
            self._server_socket.settimeout(1.0)  # Allow periodic check of _running flag

            while self._running:
                try:
                    client_socket, address = self._server_socket.accept()
                    self._log.debug(f"Connection from {address}")
                    # Limit concurrent connections to prevent resource exhaustion
                    if self._connection_semaphore.acquire(blocking=False):
                        client_thread = threading.Thread(target=self._handle_client, args=(client_socket,), daemon=True)
                        client_thread.start()
                    else:
                        # Too many connections, reject this one
                        self._log.warning(f"Connection limit reached, rejecting {address}")
                        try:
                            response = {"success": False, "error": "Server busy, too many connections"}
                            client_socket.sendall((json.dumps(response) + "\n").encode("utf-8"))
                        finally:
                            client_socket.close()
                except socket.timeout:
                    continue
                except Exception as e:
                    if self._running:
                        self._log.error(f"Error accepting connection: {e}")
        except Exception as e:
            self._log.error(f"Server error: {e}")
        finally:
            if self._server_socket:
                self._server_socket.close()

    def _execute(self, command: str, params: dict) -> dict:
        """Run one command and return the response dict."""
        if command not in self._commands:
            return {"success": False, "error": f"Unknown command: {command}"}
        try:
            # The agent session admits the command first. While a stop is in progress or a human drives, only reads,
            # ping and the session commands are served. An action command is counted while it runs, so that a take
            # over knows when the agent's work ended.
            with self.microscope.agent_session.admit(command):
                # While the stage homes, only reads, ping and the session commands are served: anything else could
                # move an axis, change the light path or start live under the homing sequence.
                if (
                    self.microscope.stage_homing_in_progress
                    and command != "ping"
                    and not command.startswith("get_")
                    and command not in SESSION_COMMANDS
                ):
                    return {"success": False, "error": "the stage is homing"}
                result = self._commands[command](**params)
                return {"success": True, "result": result}
        except AgentSessionRefused as e:
            return {"success": False, "error": str(e)}
        except Exception as e:
            self._log.error(f"Command '{command}' failed: {e}\n{traceback.format_exc()}")
            return {"success": False, "error": str(e)}

    def _handle_client(self, client_socket: socket.socket):
        """Handle a single client connection."""
        try:
            client_socket.settimeout(30.0)

            # Receive data (simple protocol: newline-delimited JSON)
            buffer = b""
            while True:
                chunk = client_socket.recv(4096)
                if not chunk:
                    break
                buffer += chunk
                if len(buffer) > MAX_BUFFER_SIZE:
                    response = {"success": False, "error": "Request too large"}
                    client_socket.sendall((json.dumps(response) + "\n").encode("utf-8"))
                    return
                if b"\n" in buffer:
                    break

            if not buffer:
                return

            # Parse command
            try:
                request = json.loads(buffer.decode("utf-8").strip())
            except json.JSONDecodeError as e:
                response = {"success": False, "error": f"Invalid JSON: {e}"}
                client_socket.sendall((json.dumps(response) + "\n").encode("utf-8"))
                return

            # Execute command
            command = request.get("command")
            params = request.get("params", {})

            response = self._execute(command, params)

            # Send response
            client_socket.sendall((json.dumps(response) + "\n").encode("utf-8"))

        except Exception as e:
            self._log.error(f"Client handler error: {e}")
        finally:
            try:
                client_socket.close()
            except Exception:
                pass  # Ignore errors during client socket cleanup
            self._connection_semaphore.release()

    # ==========================================================================
    # Command implementations
    # ==========================================================================

    @schema_method
    def _cmd_ping(self) -> Dict[str, Any]:
        """Check if the microscope control server is running and responsive."""
        return {"status": "ok", "message": "Microscope control server is running"}

    @schema_method
    def _cmd_get_position(self) -> Dict[str, float]:
        """Get current XYZ stage position in millimeters."""
        pos = self.microscope.stage.get_pos()
        return {
            "x_mm": pos.x_mm,
            "y_mm": pos.y_mm,
            "z_mm": pos.z_mm,
        }

    @schema_method
    def _cmd_move_to(
        self,
        x_mm: Optional[float] = Field(None, description="Target X position in millimeters"),
        y_mm: Optional[float] = Field(None, description="Target Y position in millimeters"),
        z_mm: Optional[float] = Field(None, description="Target Z position in millimeters"),
        blocking: bool = Field(True, description="Wait for move to complete before returning"),
    ) -> Dict[str, Any]:
        """Move stage to absolute XYZ position in millimeters.

        Refused while anything else drives the stage: an acquisition, a move to or from the loading position or the
        stay there, a home."""
        with self._holding_stage(blocking):
            if x_mm is not None:
                self.microscope.move_x_to(x_mm, blocking=blocking)
            if y_mm is not None:
                self.microscope.move_y_to(y_mm, blocking=blocking)
            if z_mm is not None:
                self.microscope.move_z_to(z_mm, blocking=blocking)

        pos = self.microscope.stage.get_pos()
        return {"moved_to": {"x_mm": pos.x_mm, "y_mm": pos.y_mm, "z_mm": pos.z_mm}}

    @schema_method
    def _cmd_move_relative(
        self,
        dx_mm: float = Field(0, description="Relative X movement in millimeters"),
        dy_mm: float = Field(0, description="Relative Y movement in millimeters"),
        dz_mm: float = Field(0, description="Relative Z movement in millimeters"),
        blocking: bool = Field(True, description="Wait for move to complete before returning"),
    ) -> Dict[str, Any]:
        """Move stage by relative amount in millimeters.

        Refused as move_to is."""
        with self._holding_stage(blocking):
            if dx_mm != 0:
                self.microscope.move_x(dx_mm, blocking=blocking)
            if dy_mm != 0:
                self.microscope.move_y(dy_mm, blocking=blocking)
            if dz_mm != 0:
                self.microscope.move_z(dz_mm, blocking=blocking)

        pos = self.microscope.stage.get_pos()
        return {"new_position": {"x_mm": pos.x_mm, "y_mm": pos.y_mm, "z_mm": pos.z_mm}}

    @contextlib.contextmanager
    def _holding_stage(self, blocking: bool):
        """Hold the stage for one move: refused (StageMotionRefused) while anything else holds it; given back when the
        move returns, or once the stage reports it stopped for a move not waited for (blocking False) or one that raised
        with its command sent (a timeout leaves the controller moving)."""
        hold = self.microscope.stage_motion.take(TCP_STAGE_MOVE)
        try:
            yield
        except BaseException:
            self.microscope.release_stage_motion_when_stopped(hold, after_failed_move=True)
            raise
        if blocking:
            hold.release()
        else:
            self.microscope.release_stage_motion_when_stopped(hold)

    def _refuse_while_stage_held(self) -> None:
        """An acquisition command, before it replaces the GUI's regions and experiment: refused while anything holds
        the stage. run_acquisition() takes the stage itself, in one step, so this is only the early answer."""
        holder = self.microscope.stage_motion.holder
        if holder:
            raise StageMotionRefused(holder)

    def _acquisition_not_started(self) -> RuntimeError:
        refusal = self.multipoint_controller.last_start_refusal
        return RuntimeError(f"Refused: {refusal}" if refusal else _ACQUISITION_NOT_STARTED)

    @schema_method
    def _cmd_home(
        self,
        objective_lowered: bool = Field(
            False,
            description="Required on a piezo-only system: true once the objective has been lowered with the focus knob",
        ),
    ) -> Dict[str, Any]:
        """Home all stage axes (X, Y, Z) to reference position.

        Refused while anything else drives the stage: an acquisition, a move to or from the loading position or the
        stay there, another move."""
        # Passed as sent: the Microscope's check counts only true (a truthy string or number is not a confirmation).
        self.microscope.home_xyz(objective_lowered=objective_lowered)
        pos = self.microscope.stage.get_pos()
        return {"homed": True, "position": {"x_mm": pos.x_mm, "y_mm": pos.y_mm, "z_mm": pos.z_mm}}

    @schema_method
    def _cmd_move_to_loading_position(self) -> Dict[str, Any]:
        """Move the stage to the loading position, as the Stage Utils button does, and reply once it is there.

        For putting a sample in or taking it out; moved is false if the stage already was there. Refused while
        something else holds the stage (an acquisition, a control-server stage move, a home), the Z lift is moving,
        an objective swap is running, or another move to or from the loading position is running; and, until
        return_from_loading_position, after a move to or from the loading position that failed (the stage stopped
        somewhere on the way) or once something else moved the stage away from the loading position."""
        return self._loading_position_move(to_loading=True)

    @schema_method
    def _cmd_return_from_loading_position(self) -> Dict[str, Any]:
        """Move the stage back from the loading position to where it was, as the Stage Utils button does.

        By way of the scanning position, then the Z lift rises and the objective comes back down. Replies once the
        stage has stopped; returned_to_pre_loading_xy is false when no earlier XY was known and the stage stopped
        at the scanning position. Refused as move_to_loading_position is, except after a failed move: the return
        is the way out of it."""
        return self._loading_position_move(to_loading=False)

    def _loading_position_move(self, to_loading: bool) -> Dict[str, Any]:
        """Run StageUtils' move on the GUI thread, so the GUI follows it (button, live view, Z lift lock), and wait
        for it to end."""
        if not QT_AVAILABLE or self.gui is None or self.gui.stageUtils is None:
            raise RuntimeError("Moving to or from the loading position needs the Squid GUI")
        # Refusals (an acquisition, a control-server move or a home holding the stage, among others) come from
        # StageUtils on the GUI thread, where the move starts: checked here, an acquisition could still start in between
        from control.widgets import UNATTENDED_MOVE_ALREADY_THERE

        stage_utils = self.gui.stageUtils
        goes_back_to_xy = not to_loading and squid.stage.utils.return_xy_mm(stage_utils.stage) is not None
        move_id = next(_LOADING_MOVE_IDS)
        finished = threading.Event()
        outcome = {}

        def on_finished(finished_id: int, success: bool, error: str):
            if finished_id != move_id:
                return  # another move ending: the button's, or one an earlier command started
            outcome.update(success=success, error=error)
            finished.set()

        # Direct: run where it is emitted (the GUI thread), since this thread has no event loop to queue it to
        stage_utils.signal_position_move_finished.connect(on_finished, Qt.DirectConnection)
        try:
            started = QMetaObject.invokeMethod(
                stage_utils,
                "start_unattended_position_move",
                Qt.BlockingQueuedConnection,
                Q_RETURN_ARG(str),
                Q_ARG(bool, to_loading),
                Q_ARG(int, move_id),
            )
            if started == UNATTENDED_MOVE_ALREADY_THERE:
                moved = False
            elif started:
                raise RuntimeError(f"Refused: {started}")
            elif not finished.wait(LOADING_POSITION_MOVE_TIMEOUT_S):
                raise TimeoutError(
                    f"The move did not report back within {LOADING_POSITION_MOVE_TIMEOUT_S:g} s; it may still be running"
                )
            elif not outcome["success"]:
                raise RuntimeError(outcome["error"])
            else:
                moved = True
        finally:
            stage_utils.signal_position_move_finished.disconnect(on_finished)

        pos = self.microscope.stage.get_pos()
        result = {"moved": moved, "position": {"x_mm": pos.x_mm, "y_mm": pos.y_mm, "z_mm": pos.z_mm}}
        if not to_loading:
            result["returned_to_pre_loading_xy"] = moved and goes_back_to_xy
        return result

    @schema_method
    def _cmd_start_live(self) -> Dict[str, Any]:
        """Start live imaging mode with continuous camera streaming."""
        self.microscope.start_live()
        return {"live": True}

    @schema_method
    def _cmd_stop_live(self) -> Dict[str, Any]:
        """Stop live imaging mode."""
        self.microscope.stop_live()
        return {"live": False}

    @schema_method
    def _cmd_acquire_image(
        self,
        save_path: Optional[str] = Field(None, description="File path to save the image (TIFF format)"),
    ) -> Dict[str, Any]:
        """Acquire a single image from the camera, optionally saving to disk."""
        with self._frames_shown_in_an_agent_session():
            image = self.microscope.acquire_image()

        result = {
            "acquired": image is not None,
        }

        if image is not None and save_path:
            import numpy as np

            try:
                # Try to save as TIFF
                import tifffile

                tifffile.imwrite(save_path, image)
                result["saved_to"] = save_path
            except ImportError:
                # Fallback to numpy
                np.save(save_path, image)
                result["saved_to"] = save_path + ".npy"

        if image is not None:
            result["shape"] = list(image.shape)
            result["dtype"] = str(image.dtype)

        return result

    _BURST_PREFIX = re.compile(r"[A-Za-z0-9_-]+")

    @schema_method
    def _cmd_acquire_burst(
        self,
        count: int = Field(..., description="Number of frames (1 to 1000)", ge=1, le=1000),
        save_dir: str = Field(..., description="Absolute path of the folder for the frames; created if missing"),
        interval_ms: float = Field(
            0,
            description="Shortest time from the start of one frame to the start of the next; 0 = as fast as possible",
            ge=0,
            le=_BURST_MAX_INTERVAL_MS,
        ),
        prefix: str = Field("burst", description="File name prefix (letters, digits, - and _)"),
        keep_light_on: bool = Field(
            False,
            description="Keep the light on for the whole burst and not only for each exposure: more frames each "
            "second, and more light on the sample. Software trigger mode only",
        ),
    ) -> Dict[str, Any]:
        """Take a series of frames at the current position and save each as a TIFF file.

        The frames have the current channel and exposure and go to <save_dir>/<prefix>_<index>.tiff. Refused while
        an acquisition runs, live view is on, or another burst runs. The command returns when the burst ended and
        all files are written. In an agent session it stops before the next frame when a take over or the end of
        the session is requested. With keep_light_on the light source is not switched for each frame."""
        import tifffile

        # schema_method fills defaults; it does not enforce limits, so the limits are checked here.
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 1000:
            raise ValueError("count must be a whole number from 1 to 1000")
        if (
            isinstance(interval_ms, bool)
            or not isinstance(interval_ms, (int, float))
            or not math.isfinite(interval_ms)  # NaN passes every comparison below and would never come due
            or not 0 <= interval_ms <= _BURST_MAX_INTERVAL_MS
        ):
            raise ValueError(f"interval_ms must be a number from 0 to {_BURST_MAX_INTERVAL_MS}")
        if not self._BURST_PREFIX.fullmatch(prefix):
            raise ValueError("prefix must have only letters, digits, - and _")
        if not os.path.isabs(save_dir):
            raise ValueError("save_dir must be an absolute path")
        if not isinstance(keep_light_on, bool):
            raise ValueError("keep_light_on must be true or false")
        if not self._burst_lock.acquire(blocking=False):
            raise RuntimeError("a burst is running")
        try:
            return self._run_burst(tifffile, count, save_dir, interval_ms / 1000.0, prefix, keep_light_on)
        finally:
            self._burst_lock.release()

    def _run_burst(
        self, tifffile, count: int, save_dir: str, interval_s: float, prefix: str, keep_light_on: bool
    ) -> Dict[str, Any]:
        # acquire_image() does not stop live view and does not exclude a running acquisition: do not share the camera.
        if self.multipoint_controller is not None and self.multipoint_controller.acquisition_in_progress():
            raise RuntimeError("an acquisition is running")
        if self.microscope.live_controller.is_live:
            raise RuntimeError("live view is on")

        session = self.microscope.agent_session
        at_start = session.status()

        def stop_requested() -> bool:
            # Also true after a take over that ended with a hand back: the burst of before must not continue.
            now = session.status()
            return (
                now["state"] in ("stopping", "human")
                or now["session_id"] != at_start["session_id"]
                or now["handover_count"] != at_start["handover_count"]
            )

        os.makedirs(save_dir, exist_ok=True)
        pos = self.microscope.stage.get_pos()
        channel = self.microscope.live_controller.currentConfiguration
        frames: List[Dict[str, Any]] = []
        stopped_early = False
        first_read: Optional[float] = None
        next_start = time.monotonic()  # the first frame starts at once
        waiter = threading.Event()
        light = self.microscope.illumination_kept_on("acquire_burst") if keep_light_on else self._light_for_each_frame()
        with _BurstWriter(tifffile) as writer:
            try:
                with self._frames_shown_in_an_agent_session(), light as take_frame:
                    for index in range(count):
                        while True:
                            if stop_requested():
                                stopped_early = True
                                break
                            remaining = next_start - time.monotonic()
                            if remaining <= 0:
                                break
                            waiter.wait(min(remaining, 0.05))
                        if stopped_early:
                            break
                        # From the start of this frame, not from a fixed grid: after a frame that took longer than
                        # the interval, the next frames do not come with no time between them.
                        next_start = time.monotonic() + interval_s
                        image = take_frame()
                        read_at = time.monotonic()
                        path = os.path.join(save_dir, f"{prefix}_{index:04d}.tiff")
                        writer.write(path, image)
                        if first_read is None:
                            first_read = read_at
                        frames.append({"path": path, "time_s": read_at - first_read})
                # The light is off now. Each file is on the disk, or this raises the error of the write that failed.
                writer.finish()
            except Exception as e:
                raise RuntimeError(f"burst stopped after {writer.drain()} frames: {e}") from e

        return {
            "frames": frames,
            "position": {"x_mm": pos.x_mm, "y_mm": pos.y_mm, "z_mm": pos.z_mm},
            "channel": channel.name if channel is not None else None,
            "exposure_ms": self.microscope.camera.get_exposure_time(),
            "stopped_early": stopped_early,
            "light_kept_on": keep_light_on,
        }

    @contextlib.contextmanager
    def _frames_shown_in_an_agent_session(self):
        """In an agent session a person watches the window: the frames of the agent's image commands go to its
        live view, as the frames of Live and Snap do. With no session nothing changes for a client."""
        if self.microscope.agent_session.status()["state"] != SessionState.AGENT.value:
            yield
            return
        with self.microscope.live_controller.frames_reach_display():
            yield

    @contextlib.contextmanager
    def _light_for_each_frame(self):
        """The default light of a burst: on for each exposure only. Gives the function that takes one frame."""
        # One hold of the light source for the whole burst. acquire_image() takes and releases its own for each
        # frame, which on a laser engine opens and closes a mechanical shutter each time.
        with self.microscope.live_controller.use_current_channel("acquire_burst"):
            yield self.microscope.acquire_image

    @schema_method
    def _cmd_set_channel(
        self,
        channel_name: str = Field(
            ..., description="Name of the channel to activate (e.g., 'BF LED matrix full', 'Fluorescence 488 nm Ex')"
        ),
    ) -> Dict[str, Any]:
        """Set the current imaging channel/illumination mode."""
        objective = self.microscope.objective_store.current_objective
        channel_config = self.microscope.live_controller.get_channel_by_name(objective, channel_name)
        if channel_config:
            self.microscope.live_controller.set_microscope_mode(channel_config)
            return {"channel": channel_name, "objective": objective}
        else:
            raise ValueError(f"Channel '{channel_name}' not found for objective '{objective}'")

    @schema_method
    def _cmd_get_channels(self) -> Dict[str, Any]:
        """Get list of available imaging channels for the current objective."""
        objective = self.microscope.objective_store.current_objective
        channels = self.microscope.live_controller.get_channels(objective)
        return {"objective": objective, "channels": [ch.name for ch in channels] if channels else []}

    @schema_method
    def _cmd_set_exposure(
        self,
        exposure_ms: float = Field(..., description="Exposure time in milliseconds", ge=0.1, le=10000),
        channel: Optional[str] = Field(
            None, description="Channel to set exposure for (applies to current if not specified)"
        ),
    ) -> Dict[str, Any]:
        """Set the exposure time in milliseconds: of the camera, or with a channel the saved value of that channel.

        With a channel: the exposure of that channel for the imaging mode in use (widefield or confocal). It is saved
        in the profile, as when it is changed in the live controls, and the channel is selected. With no channel:
        the camera only, until a channel is selected.
        """
        if channel:
            objective = self.microscope.objective_store.current_objective
            self.microscope.set_exposure_time(channel, exposure_ms, objective)
        else:
            self.microscope.camera.set_exposure_time(exposure_ms)
        return {"exposure_ms": exposure_ms}

    @schema_method
    def _cmd_set_illumination_intensity(
        self,
        channel: str = Field(..., description="Channel name (e.g., 'Fluorescence 488 nm Ex')"),
        intensity: float = Field(..., description="Intensity value (0-100%)", ge=0, le=100),
    ) -> Dict[str, Any]:
        """Set illumination/laser intensity for a specific channel (0-100%); the value is saved for that channel.

        The value is for the imaging mode in use (widefield or confocal). It is saved in the profile, as when it is
        changed in the live controls, and the channel is selected.
        """
        self.microscope.set_illumination_intensity(channel, intensity)
        return {"channel": channel, "intensity": intensity}

    @schema_method
    def _cmd_get_objectives(self) -> Dict[str, Any]:
        """Get list of available objectives and the currently selected one."""
        objectives = list(self.microscope.objective_store.objectives_dict.keys())
        current = self.microscope.objective_store.current_objective
        return {"objectives": objectives, "current": current}

    @schema_method
    def _cmd_set_objective(
        self,
        objective_name: str = Field(
            ..., description="Name of the objective to select (e.g., '4x', '10x', '20x', '40x')"
        ),
    ) -> Dict[str, Any]:
        """Set the current objective lens."""
        self.microscope.set_objective(objective_name)
        return {"objective": objective_name}

    @schema_method
    def _cmd_get_current_objective(self) -> Dict[str, Any]:
        """Get the current objective."""
        return {"objective": self.microscope.objective_store.current_objective}

    @schema_method
    def _cmd_turn_on_illumination(self) -> Dict[str, Any]:
        """Turn on the illumination for the current channel."""
        self.microscope.live_controller.hold_current_channel("tcp")  # wakes the line; opens a mechanical shutter
        self.microscope.live_controller.turn_on_illumination()
        return {"illumination": "on"}

    @schema_method
    def _cmd_turn_off_illumination(self) -> Dict[str, Any]:
        """Turn off all illumination."""
        self.microscope.live_controller.turn_off_illumination()
        self.microscope.live_controller.release_current_channel("tcp")
        return {"illumination": "off"}

    @schema_method
    def _cmd_get_status(self) -> Dict[str, Any]:
        """Get comprehensive microscope status including position, objective, and camera settings."""
        pos = self.microscope.stage.get_pos()
        objective = self.microscope.objective_store.current_objective

        status = {
            "position": {
                "x_mm": pos.x_mm,
                "y_mm": pos.y_mm,
                "z_mm": pos.z_mm,
            },
            "objective": objective,
            "camera": {
                "exposure_ms": self.microscope.camera.get_exposure_time(),
            },
            "live_controller": {
                "is_live": (
                    self.microscope.live_controller.is_live
                    if hasattr(self.microscope.live_controller, "is_live")
                    else None
                ),
            },
        }

        return status

    def _give_control_to_the_agent(self, kind: str, note: str = "") -> None:
        """Begin and hand back give the control to the agent. The window does them on the GUI thread, so that its
        input shield and the control panel lock are in place before the agent can send a command."""
        if self.gui is None:
            raise AgentSessionRefused("an agent session needs the Squid window")
        refusal = self.gui.run_agent_session_transition(kind, note)
        if refusal:
            raise AgentSessionRefused(refusal)

    @schema_method
    def _cmd_begin_agent_session(self) -> Dict[str, Any]:
        """Begin an agent session: the agent drives, and the Squid window ignores input until a human takes over."""
        self._give_control_to_the_agent("begin")
        return {"state": SessionState.AGENT.value, "session_id": self.microscope.agent_session.session_id}

    @schema_method
    def _cmd_take_over(self) -> Dict[str, Any]:
        """Take the control from the agent for a human. Returns the state after the call ('stopping' at first)."""
        state = self.microscope.agent_session.request_stop(SessionState.HUMAN, "take over")
        return {"state": state.value}

    @schema_method
    def _cmd_hand_back(
        self,
        note: str = Field("", description="One line from the human about the work that they did"),
    ) -> Dict[str, Any]:
        """Give the control back to the agent after a human drove."""
        self._give_control_to_the_agent("hand_back", note)
        return {"state": SessionState.AGENT.value}

    @schema_method
    def _cmd_end_agent_session(self) -> Dict[str, Any]:
        """End the agent session. From 'agent' it goes through 'stopping' first."""
        return {"state": self.microscope.agent_session.end().value}

    @schema_method
    def _cmd_get_agent_session(self) -> Dict[str, Any]:
        """The agent session: state, commands in progress, what a stop waits for, and the last handover."""
        return self.microscope.agent_session.status()

    _AUTOFOCUS_TIMEOUT_S = 120.0

    @schema_method
    def _cmd_autofocus(
        self,
        n_planes: int = Field(10, description="Number of planes (3 to 50)", ge=3, le=50),
        step_um: float = Field(1.524, description="Distance between two planes in um (more than 0, at most 50)"),
        measure: Optional[str] = Field(
            None, description="Focus measure for this call: LAPE, GLVA or TENENGRAD. Default: the setting of Squid"
        ),
        save_dir: Optional[str] = Field(
            None,
            description="Absolute path of a folder; created if missing. The part of each plane that the measure "
            "used is saved there as plane_<index>.tiff",
        ),
    ) -> Dict[str, Any]:
        """Run the contrast autofocus of Squid at the current position and move to the sharpest plane.

        The planes are around the current Z, n_planes steps of step_um. It is the sweep of the Autofocus button:
        the frames stay in memory, the measure is taken on the centre of the image, and the sweep stops early when
        the measure falls clearly below its largest value. The reply has the Z, the planes with their focus
        measure (from below), the index of the sharpest plane, and the time. Refused while an acquisition or
        another autofocus runs. Live view is stopped for the sweep and started again."""
        from control.core.auto_focus_controller import AutoFocusController

        # schema_method fills defaults; it does not enforce limits, so the limits are checked here.
        if isinstance(n_planes, bool) or not isinstance(n_planes, int) or not 3 <= n_planes <= 50:
            raise ValueError("n_planes must be a whole number from 3 to 50")
        if (
            isinstance(step_um, bool)
            or not isinstance(step_um, (int, float))
            or not math.isfinite(step_um)
            or not 0 < step_um <= 50
        ):
            raise ValueError("step_um must be a number above 0 and at most 50")
        operator = None
        if measure is not None:
            names = [option.name for option in control._def.FocusMeasureOperator]
            if str(measure).upper() not in names:
                raise ValueError(f"measure must be one of {', '.join(names)}")
            operator = control._def.FocusMeasureOperator[str(measure).upper()]
        if save_dir is not None and not os.path.isabs(save_dir):
            raise ValueError("save_dir must be an absolute path")
        if self.multipoint_controller is not None and self.multipoint_controller.acquisition_in_progress():
            raise RuntimeError("an acquisition is running")

        if self.gui is not None:  # the window's controller: the planes also go to its display
            controller = self.gui.autofocusController
        else:
            if self._own_autofocus_controller is None:
                self._own_autofocus_controller = AutoFocusController(
                    self.microscope.camera,
                    self.microscope.stage,
                    self.microscope.live_controller,
                    self.microscope.low_level_drivers.microcontroller,
                    lambda: None,
                    lambda image: None,
                    self.microscope.addons.nl5,
                )
            controller = self._own_autofocus_controller
        with self._autofocus_lock:  # two clients at one time: one of them gets the refusal
            if controller.autofocus_in_progress:
                raise RuntimeError("an autofocus is running")
            # The values of the window's Autofocus panel are put back after the sweep.
            panel = (controller.N, controller.deltaZ, controller.focus_measure_operator, controller.keep_plane_images)
            start_z_mm = self.microscope.stage.get_pos().z_mm
            began = time.monotonic()
            controller.set_N(n_planes)
            controller.set_deltaZ(step_um)
            controller.focus_measure_operator = operator
            controller.keep_plane_images = save_dir is not None
            try:
                controller.autofocus(focus_map_override=True)  # the sweep, also when the window uses a focus map
            except BaseException:
                controller.N, controller.deltaZ, controller.focus_measure_operator, controller.keep_plane_images = panel
                raise
        try:
            deadline = began + self._AUTOFOCUS_TIMEOUT_S
            while controller.autofocus_in_progress:
                if time.monotonic() > deadline:
                    raise RuntimeError(f"autofocus did not end in {self._AUTOFOCUS_TIMEOUT_S:.0f} s")
                time.sleep(0.005)
            planes = list(controller.last_planes)
        finally:
            controller.N, controller.deltaZ, controller.focus_measure_operator, controller.keep_plane_images = panel
        seconds = time.monotonic() - began
        if not planes:
            # The sweep of Squid ends at the lowest plane when no frame came: go back to where the stage was.
            self.microscope.stage.move_z_to(start_z_mm)
            raise RuntimeError("autofocus got no frame from the camera; the stage is back at its start Z")

        measures = [float(focus_measure) for _, focus_measure, _ in planes]
        reply_planes = [{"z_mm": z_mm, "focus_measure": value} for (z_mm, _, _), value in zip(planes, measures)]
        if save_dir is not None:  # after the sweep: a file write does not delay a plane
            import tifffile

            os.makedirs(save_dir, exist_ok=True)
            for index, ((_, _, image), plane) in enumerate(zip(planes, reply_planes)):
                plane["path"] = os.path.join(save_dir, f"plane_{index:02d}.tiff")
                tifffile.imwrite(plane["path"], image)
        z_mm = self.microscope.stage.get_pos().z_mm
        return {
            "z_mm": z_mm,
            "moved_um": (z_mm - start_z_mm) * 1000.0,
            "best_index": measures.index(max(measures)),
            "planes": reply_planes,
            "measure": (operator or control._def.FOCUS_MEASURE_OPERATOR).name,
            "stopped_early": len(planes) < n_planes,
            "seconds": round(seconds, 2),
        }

    @schema_method
    def _cmd_acquire_laser_af_image(
        self,
        save_path: Optional[str] = Field(None, description="File path to save the image"),
        use_last_frame: bool = Field(True, description="Use last captured frame instead of triggering new capture"),
    ) -> Dict[str, Any]:
        """Acquire an image from the laser autofocus camera."""
        if not self.microscope.addons.camera_focus:
            raise RuntimeError("Laser AF camera not available")

        camera_focus = self.microscope.addons.camera_focus
        image = None

        if use_last_frame:
            # Get the last captured frame from the camera's buffer
            current_frame = getattr(camera_focus, "_current_frame", None)
            if current_frame is not None:
                import numpy as np

                image = np.squeeze(current_frame.frame)
        else:
            # Trigger a new capture
            camera_focus.send_trigger()
            image = camera_focus.read_frame()

        result = {
            "acquired": image is not None,
            "used_last_frame": use_last_frame,
        }

        if image is not None and save_path:
            try:
                import tifffile

                tifffile.imwrite(save_path, image)
                result["saved_to"] = save_path
            except ImportError:
                import numpy as np

                np.save(save_path, image)
                result["saved_to"] = save_path + ".npy"

        if image is not None:
            result["shape"] = list(image.shape)
            result["dtype"] = str(image.dtype)

        return result

    @schema_method
    def _cmd_run_acquisition(
        self,
        wells: str = Field(..., description="Well selection string (e.g., 'A1:B3' for range or 'A1,A2,B1' for list)"),
        channels: List[str] = Field(
            ...,
            description="List of channel names to acquire (e.g., ['Fluorescence 488 nm Ex', 'Fluorescence 561 nm Ex'])",
        ),
        nx: int = Field(2, description="Number of sites in X per well", ge=1, le=100),
        ny: int = Field(2, description="Number of sites in Y per well", ge=1, le=100),
        experiment_id: Optional[str] = Field(None, description="Experiment ID (auto-generated if not provided)"),
        base_path: Optional[str] = Field(None, description="Base path for saving images"),
        wellplate_format: str = Field(
            "96 well plate", description="Wellplate format (e.g., '6 well plate', '96 well plate', '384 well plate')"
        ),
        overlap_percent: float = Field(
            10.0,
            description="Overlap between FOVs in percent (negative values add spacing)",
            ge=-1000,
            le=99,
        ),
    ) -> Dict[str, Any]:
        """Run a multi-point acquisition across wells using the MultiPointController."""
        import os

        import control._def

        # Check requirements
        if not self.multipoint_controller:
            raise RuntimeError(
                "MultiPointController not available. Make sure the GUI is running with control server enabled."
            )

        if not self.scan_coordinates:
            raise RuntimeError(
                "ScanCoordinates not available. Make sure the GUI is running with control server enabled."
            )

        # Check if acquisition already running
        if self.multipoint_controller.acquisition_in_progress():
            raise RuntimeError("Acquisition already in progress")
        self._refuse_while_stage_held()

        # Parse well coordinates (raises on unknown formats)
        well_coords = self._parse_wells(wells, wellplate_format)

        if not well_coords:
            raise ValueError(f"Could not parse wells: {wells}")

        # Validate channels exist
        objective = self.microscope.objective_store.current_objective
        available_channels = self.microscope.live_controller.get_channels(objective)
        available_channel_names = [ch.name for ch in available_channels] if available_channels else []

        invalid_channels = [ch for ch in channels if ch not in available_channel_names]
        if invalid_channels:
            raise ValueError(f"Invalid channels: {invalid_channels}. Available: {available_channel_names}")

        # Set up paths
        if not base_path:
            base_path = (
                control._def.DEFAULT_SAVING_PATH
                if hasattr(control._def, "DEFAULT_SAVING_PATH")
                else "/tmp/squid_acquisitions"
            )
        if not experiment_id:
            experiment_id = "MCP_acquisition"

        # Configure the MultiPointController
        try:
            # Clear existing regions and set up new wells
            self.scan_coordinates.clear_regions()

            # Get current Z position for the regions
            current_z = self.microscope.stage.get_pos().z_mm

            # Add each well as a flexible region with NX x NY grid
            for well_id, (well_x, well_y) in well_coords.items():
                self.scan_coordinates.add_flexible_region(
                    region_id=well_id,
                    center_x=well_x,
                    center_y=well_y,
                    center_z=current_z,
                    Nx=nx,
                    Ny=ny,
                    overlap_percent=overlap_percent,
                )

            # Sort coordinates for efficient scanning pattern
            self.scan_coordinates.sort_coordinates()

            # Set acquisition parameters on the controller
            self.multipoint_controller.set_NX(1)  # Already handled by flexible regions
            self.multipoint_controller.set_NY(1)
            self.multipoint_controller.set_NZ(1)  # No Z-stack for now
            self.multipoint_controller.set_Nt(1)  # Single timepoint

            # Set the selected channels
            self.multipoint_controller.set_selected_configurations(channels)

            # Set the base path and start new experiment
            self.multipoint_controller.set_base_path(base_path)
            self.multipoint_controller.start_new_experiment(experiment_id)

            # Calculate total FOVs for status reporting
            total_fovs = sum(len(coords) for coords in self.scan_coordinates.region_fov_coordinates.values())
            total_images = total_fovs * len(channels)

            # Run the acquisition (non-blocking - runs in worker thread)
            if not self.multipoint_controller.run_acquisition():
                raise self._acquisition_not_started()

            return {
                "started": True,
                "wells": wells,
                "well_count": len(well_coords),
                "channels": channels,
                "sites_per_well": nx * ny,
                "total_fovs": total_fovs,
                "total_images": total_images,
                "experiment_id": self.multipoint_controller.experiment_ID,
                "save_dir": os.path.join(base_path, self.multipoint_controller.experiment_ID),
            }

        except Exception as e:
            self._log.error(f"Failed to start acquisition: {e}")
            import traceback

            self._log.error(traceback.format_exc())
            raise RuntimeError(f"Failed to start acquisition: {str(e)}") from e

    def _parse_wells(self, wells: str, wellplate_format: str) -> Dict[str, tuple]:
        """Parse 'A1:B3' / 'A1,A2,B1' into {well_id: (x_mm, y_mm)} (shared with the acquisition-settings module).

        Resolves through plate_transform_for(wellplate_format), so WELLPLATE_OFFSET is applied like at
        every other site and an unknown format raises instead of falling back to invented geometry.
        """
        return parse_wells(wells, wellplate_format)

    @schema_method
    def _cmd_get_acquisition_status(self) -> Dict[str, Any]:
        """Get the status of the current acquisition including progress information."""
        if not self.multipoint_controller:
            raise RuntimeError("MultiPointController not available")

        in_progress = self.multipoint_controller.acquisition_in_progress()

        result = {
            "in_progress": in_progress,
            "status": "running" if in_progress else "idle",
        }

        # Add worker progress if available
        if self.multipoint_controller.multiPointWorker:
            worker = self.multipoint_controller.multiPointWorker
            # The worker may have progress attributes we can check
            if hasattr(worker, "current_fov_index"):
                result["current_fov"] = worker.current_fov_index
            if hasattr(worker, "total_fovs"):
                result["total_fovs"] = worker.total_fovs

        # Add experiment info if available
        if self.multipoint_controller.experiment_ID:
            result["experiment_id"] = self.multipoint_controller.experiment_ID
        if self.multipoint_controller.base_path:
            result["base_path"] = self.multipoint_controller.base_path

        return result

    @schema_method
    def _cmd_abort_acquisition(self) -> Dict[str, Any]:
        """Abort the current running acquisition."""
        if not self.multipoint_controller:
            raise RuntimeError("MultiPointController not available")

        if not self.multipoint_controller.acquisition_in_progress():
            raise RuntimeError("No acquisition in progress")

        # Use the controller's abort mechanism (handle both spellings for compatibility)
        if hasattr(self.multipoint_controller, "request_abort_acquisition"):
            self.multipoint_controller.request_abort_acquisition()
        else:
            # Legacy misspelled method name
            self.multipoint_controller.request_abort_aquisition()
        return {"aborted": True}

    def _get_widget_for_type(self, widget_type: str):
        """Get the acquisition widget for a given widget type.

        Returns None if GUI is not available or widget type is not found.
        """
        if not self.gui:
            return None

        if widget_type == "wellplate" and hasattr(self.gui, "wellplateMultiPointWidget"):
            return self.gui.wellplateMultiPointWidget
        if widget_type == "flexible" and hasattr(self.gui, "flexibleMultiPointWidget"):
            return self.gui.flexibleMultiPointWidget
        return None

    def _update_gui_from_yaml(self, yaml_data, yaml_path: str) -> None:
        """Refresh the acquisition tab's controls from the YAML and wait for it.

        Blocking on purpose: the tab's _apply_yaml_settings rebuilds the shared ScanCoordinates from its
        controls, so it must finish before apply_acquisition_settings() rebuilds them from the file - a
        queued call would race it (QTimer.singleShot from a non-Qt thread never fires at all). The slot's
        dialogs are unreachable here: the file parsed and validate_hardware() passed before this call.
        """
        if not QT_AVAILABLE:
            return

        widget = self._get_widget_for_type(yaml_data.widget_type)
        if not widget:
            self._log.warning(f"Cannot update GUI: No widget found for type '{yaml_data.widget_type}'")
            return
        if not hasattr(widget, "load_acquisition_yaml_slot"):
            self._log.warning(f"Widget {type(widget).__name__} lacks load_acquisition_yaml_slot")
            return

        try:
            # invokeMethod returns None when the call is made (PyQt5 and PyQt6) and raises when it cannot be.
            QMetaObject.invokeMethod(
                widget, "load_acquisition_yaml_slot", Qt.BlockingQueuedConnection, Q_ARG(str, yaml_path)
            )
        except Exception as e:
            self._log.error(f"Failed to update GUI from YAML: {e}")

    def _set_gui_acquisition_state(self, yaml_data, is_running: bool) -> None:
        """Update GUI widget state to reflect acquisition running/stopped.

        Uses QMetaObject.invokeMethod with Qt.BlockingQueuedConnection to ensure
        the GUI update completes on the main thread before this method returns.
        This is Qt's recommended approach for cross-thread synchronous method calls.

        Note: This uses a different pattern than _update_gui_from_yaml because this method
        MUST complete before run_acquisition() is called, otherwise napari layers get
        initialized with wrong scale parameters (race condition). The QTimer.singleShot
        pattern used elsewhere doesn't guarantee completion before the next line executes.
        """
        if not QT_AVAILABLE:
            return

        widget = self._get_widget_for_type(yaml_data.widget_type)
        if widget is None:
            self._log.warning(f"Cannot update GUI state: No widget found for type '{yaml_data.widget_type}'")
            return

        if not hasattr(widget, "set_acquisition_running_state"):
            self._log.warning(f"Widget {type(widget).__name__} lacks set_acquisition_running_state method")
            return

        # Use BlockingQueuedConnection to call method on main thread and wait for completion
        # This ensures GUI is fully updated before run_acquisition() is called
        try:
            # invokeMethod returns None when the call is made (PyQt5 and PyQt6) and raises when it cannot be.
            QMetaObject.invokeMethod(
                widget,
                "set_acquisition_running_state",
                Qt.BlockingQueuedConnection,
                Q_ARG(bool, is_running),
                Q_ARG(int, yaml_data.nz),
                Q_ARG(float, yaml_data.delta_z_um),
            )
        except Exception as e:
            self._log.error(f"Failed to update GUI acquisition state on {type(widget).__name__}: {e}")

    def _validate_channels(self, channel_names: List[str], current_objective: str) -> List[str]:
        """Validate that requested channels exist for the current objective.

        Returns the list of available channel names.
        Raises ValueError if any requested channels are invalid.
        """
        available_channels = self.microscope.config_repo.get_merged_channels(current_objective)
        available_channel_names = [ch.name for ch in available_channels] if available_channels else []

        invalid_channels = [ch for ch in channel_names if ch not in available_channel_names]
        if invalid_channels:
            raise ValueError(f"Invalid channels: {invalid_channels}. Available: {available_channel_names}")

        return available_channel_names

    @schema_method
    def _cmd_run_acquisition_from_yaml(
        self,
        yaml_path: str = Field(..., description="Path to acquisition.yaml file saved by the GUI"),
        wells: Optional[str] = Field(
            None, description="Override wells (e.g., 'A1:B3'). If None, use regions from YAML"
        ),
        experiment_id: Optional[str] = Field(None, description="Override experiment ID. If None, auto-generate"),
        base_path: Optional[str] = Field(None, description="Override save path. If None, use default"),
    ) -> AcquisitionResult:
        """Run acquisition using settings from a previously-saved acquisition.yaml file.

        This command loads all acquisition parameters from a YAML file that was saved
        during a previous acquisition (including z-stack, timelapse, channels, autofocus,
        and region coordinates - wellplate or flexible), updates the GUI to reflect these
        settings, and starts the acquisition. Regions and every controller setting come from the
        file through control.core.acquisition_settings (shared with the fluidics protocol runner).
        """
        import os

        import control._def
        from control.acquisition_yaml_loader import parse_acquisition_yaml, validate_hardware

        self._log.info(f"Starting acquisition from YAML: {yaml_path}")

        # Validate file exists
        if not os.path.exists(yaml_path):
            raise FileNotFoundError(f"YAML file not found: {yaml_path}")

        # Check requirements
        if not self.multipoint_controller:
            raise RuntimeError(
                "MultiPointController not available. Make sure the GUI is running with control server enabled."
            )

        if not self.scan_coordinates:
            raise RuntimeError(
                "ScanCoordinates not available. Make sure the GUI is running with control server enabled."
            )

        # Check if acquisition already running
        if self.multipoint_controller.acquisition_in_progress():
            raise RuntimeError("Acquisition already in progress")
        self._refuse_while_stage_held()

        # Parse YAML file
        try:
            yaml_data = parse_acquisition_yaml(yaml_path)
        except Exception as e:
            raise ValueError(f"Failed to parse YAML file: {e}") from e

        # Validate hardware configuration (objective, binning, piezo)
        current_binning = None
        try:
            camera = getattr(self.microscope, "camera", None)
            if camera and hasattr(camera, "get_binning"):
                current_binning = tuple(camera.get_binning())
        except Exception as e:
            self._log.warning(f"Could not get camera binning for validation: {e}")

        if current_binning is None:
            self._log.warning("Skipping binning validation - could not determine current camera binning")
            current_binning = (1, 1)  # Default for validation (will skip binning check)

        current_objective = self.microscope.objective_store.current_objective
        piezo = self.multipoint_controller.piezo
        validation = validate_hardware(
            yaml_data,
            current_objective,
            current_binning,
            piezo_travel_um=piezo.range_um if piezo is not None else None,
        )

        if not validation.is_valid:
            raise RuntimeError(f"Hardware configuration mismatch:\n{validation.message}")

        # Update GUI widgets (thread-safe) if GUI is available
        self._update_gui_from_yaml(yaml_data, yaml_path)

        # Validate channels exist (raises ValueError if invalid)
        self._validate_channels(yaml_data.channel_names, current_objective)

        # Set up paths - require explicit DEFAULT_SAVING_PATH configuration
        if not base_path:
            default_path = getattr(control._def, "DEFAULT_SAVING_PATH", None)
            if not default_path:
                raise RuntimeError(
                    "No base_path provided and DEFAULT_SAVING_PATH not configured in control._def. "
                    "Please provide a base_path parameter or configure DEFAULT_SAVING_PATH."
                )
            base_path = default_path
        if not experiment_id:
            experiment_id = f"YAML_acquisition_{int(time.time())}"

        # Configure the MultiPointController
        try:
            # Regions + every controller field, shared with the fluidics protocol runner
            apply_acquisition_settings(
                self.multipoint_controller, self.scan_coordinates, self.microscope, yaml_data, wells=wells
            )

            # Set the base path and start new experiment
            self.multipoint_controller.set_base_path(base_path)
            # Light settings of the file for this run only; None for a file that has none.
            channel_overrides = yaml_data.channel_overrides or None
            self.multipoint_controller.start_new_experiment(experiment_id, channel_overrides=channel_overrides)

            # Calculate total FOVs for status reporting
            total_fovs = sum(len(coords) for coords in self.scan_coordinates.region_fov_coordinates.values())
            total_images = total_fovs * len(yaml_data.channel_names) * yaml_data.nz * yaml_data.nt

            # Update GUI to reflect acquisition in progress BEFORE starting
            # (must happen before run_acquisition so the event loop can process it)
            self._set_gui_acquisition_state(yaml_data, is_running=True)

            # Run the acquisition (non-blocking - runs in worker thread)
            if not self.multipoint_controller.run_acquisition(channel_overrides=channel_overrides):
                self._set_gui_acquisition_state(yaml_data, is_running=False)
                raise self._acquisition_not_started()

            self._log.info(
                f"Acquisition started: {total_fovs} FOVs, {len(yaml_data.channel_names)} channels, "
                f"nz={yaml_data.nz}, nt={yaml_data.nt}, total_images={total_images}"
            )

            return {
                "started": True,
                "yaml_path": yaml_path,
                "widget_type": yaml_data.widget_type,
                "region_count": len(self.scan_coordinates.region_fov_coordinates),
                "channels": yaml_data.channel_names,
                "nz": yaml_data.nz,
                "nt": yaml_data.nt,
                "total_fovs": total_fovs,
                "total_images": total_images,
                "experiment_id": self.multipoint_controller.experiment_ID,
                "save_dir": os.path.join(base_path, self.multipoint_controller.experiment_ID),
            }

        except Exception as e:
            self._log.error(f"Failed to start acquisition from YAML: {e}")
            self._log.error(traceback.format_exc())
            raise RuntimeError(f"Failed to start acquisition: {str(e)}") from e

    @schema_method
    def _cmd_set_performance_mode(
        self,
        enabled: bool = Field(..., description="Enable (true) or disable (false) performance mode"),
    ) -> Dict[str, Any]:
        """Enable or disable performance mode (disables mosaic view to save RAM, ~14% faster)."""
        if not self.gui:
            raise RuntimeError("GUI reference not available")

        if not hasattr(self.gui, "performanceModeToggle"):
            raise RuntimeError("Performance mode toggle not available in GUI")

        # Use QTimer.singleShot to safely modify Qt widgets from the socket thread.
        # This schedules the call to run on the Qt main thread event loop.
        if QT_AVAILABLE:
            # Thread-safe: schedule toggle on main Qt thread
            QTimer.singleShot(0, lambda: self.gui.performanceModeToggle.setChecked(enabled))
            # Give Qt event loop time to process
            time.sleep(0.1)
        else:
            # Fallback: direct call (may cause issues if called from non-Qt thread)
            self.gui.performanceModeToggle.setChecked(enabled)

        return {
            "performance_mode": self.gui.performance_mode,
            "message": f"Performance mode {'enabled' if enabled else 'disabled'}",
        }

    @schema_method
    def _cmd_get_performance_mode(self) -> Dict[str, Any]:
        """Get the current performance mode state."""
        if not self.gui:
            raise RuntimeError("GUI reference not available")

        return {"performance_mode": getattr(self.gui, "performance_mode", False)}

    # ==========================================================================
    # View debug settings (for RAM usage debugging)
    # ==========================================================================

    @schema_method
    def _cmd_get_view_settings(self) -> Dict[str, Any]:
        """Get current view settings (downsampled-view auto-save flags, mosaic display)."""
        return {
            "save_downsampled_overview": control._def.SAVE_DOWNSAMPLED_OVERVIEW,
            "save_downsampled_well_images": control._def.SAVE_DOWNSAMPLED_WELL_IMAGES,
            "display_mosaic_view": control._def.USE_NAPARI_FOR_MOSAIC_DISPLAY,
            "mosaic_view_target_pixel_size_um": control._def.MOSAIC_VIEW_TARGET_PIXEL_SIZE_UM,
            "performance_mode": getattr(self.gui, "performance_mode", False) if self.gui else None,
        }

    @schema_method
    def _cmd_set_save_downsampled_overview(
        self,
        enabled: bool = Field(..., description="Enable (true) or disable (false) saving the downsampled overview TIFF"),
    ) -> Dict[str, Any]:
        """Enable or disable saving the whole-canvas downsampled overview (affects next acquisition)."""
        if not isinstance(enabled, bool):
            raise TypeError(f"enabled must be a boolean, got {type(enabled).__name__}")
        control._def.SAVE_DOWNSAMPLED_OVERVIEW = enabled
        return {
            "save_downsampled_overview": control._def.SAVE_DOWNSAMPLED_OVERVIEW,
            "message": f"Downsampled overview save {'enabled' if enabled else 'disabled'} (takes effect on next acquisition)",
        }

    @schema_method
    def _cmd_set_save_downsampled_images(
        self,
        enabled: bool = Field(..., description="Enable (true) or disable (false) saving downsampled well images"),
    ) -> Dict[str, Any]:
        """Enable or disable saving per-well downsampled TIFFs (affects next acquisition)."""
        if not isinstance(enabled, bool):
            raise TypeError(f"enabled must be a boolean, got {type(enabled).__name__}")
        control._def.SAVE_DOWNSAMPLED_WELL_IMAGES = enabled
        return {
            "save_downsampled_well_images": control._def.SAVE_DOWNSAMPLED_WELL_IMAGES,
            "message": f"Saving downsampled well images {'enabled' if enabled else 'disabled'} (takes effect on next acquisition)",
        }

    @schema_method
    def _cmd_set_display_mosaic_view(
        self,
        enabled: bool = Field(..., description="Enable (true) or disable (false) mosaic view display"),
    ) -> Dict[str, Any]:
        """Enable or disable mosaic view display (takes effect immediately, checked on each updateMosaic call)."""
        if not isinstance(enabled, bool):
            raise TypeError(f"enabled must be a boolean, got {type(enabled).__name__}")
        control._def.USE_NAPARI_FOR_MOSAIC_DISPLAY = enabled
        return {
            "display_mosaic_view": control._def.USE_NAPARI_FOR_MOSAIC_DISPLAY,
            "message": f"Mosaic view display {'enabled' if enabled else 'disabled'} (takes effect immediately)",
        }

    @schema_method
    def _cmd_set_view_settings(
        self,
        save_downsampled_overview: Optional[bool] = Field(
            None, description="Enable/disable saving the downsampled overview TIFF"
        ),
        save_downsampled_well_images: Optional[bool] = Field(
            None, description="Enable/disable saving per-well downsampled TIFFs"
        ),
        display_mosaic_view: Optional[bool] = Field(None, description="Enable/disable mosaic view display"),
    ) -> Dict[str, Any]:
        """Set multiple view settings at once for RAM debugging (mosaic view: immediate; others: next acquisition)."""
        changes = []

        # isinstance, not "is not None": a value that is not a boolean leaves the setting as it is
        if isinstance(save_downsampled_overview, bool):
            control._def.SAVE_DOWNSAMPLED_OVERVIEW = save_downsampled_overview
            changes.append(f"save_downsampled_overview={'enabled' if save_downsampled_overview else 'disabled'}")

        if isinstance(save_downsampled_well_images, bool):
            control._def.SAVE_DOWNSAMPLED_WELL_IMAGES = save_downsampled_well_images
            changes.append(f"save_downsampled_well_images={'enabled' if save_downsampled_well_images else 'disabled'}")

        if isinstance(display_mosaic_view, bool):
            control._def.USE_NAPARI_FOR_MOSAIC_DISPLAY = display_mosaic_view
            changes.append(f"display_mosaic_view={'enabled' if display_mosaic_view else 'disabled'}")

        return {
            "save_downsampled_overview": control._def.SAVE_DOWNSAMPLED_OVERVIEW,
            "save_downsampled_well_images": control._def.SAVE_DOWNSAMPLED_WELL_IMAGES,
            "display_mosaic_view": control._def.USE_NAPARI_FOR_MOSAIC_DISPLAY,
            "changes": changes,
            "message": "Settings updated (mosaic view: immediate; others: next acquisition)",
        }

    @schema_method
    def _cmd_get_schemas(self) -> Dict[str, Any]:
        """Get JSON schemas for all available commands (useful for AI agents)."""
        schemas = {}
        for cmd_name, cmd_func in self._commands.items():
            if hasattr(cmd_func, "_schema"):
                schemas[cmd_name] = cmd_func._schema
            else:
                # Basic schema for non-decorated methods
                schemas[cmd_name] = {
                    "name": cmd_name,
                    "description": cmd_func.__doc__.strip().split("\n")[0] if cmd_func.__doc__ else "",
                    "parameters": {},
                    "required": [],
                }
        return {"schemas": schemas}

    @schema_method
    def _cmd_python_exec(
        self,
        code: str = Field(
            ..., description="Python code to execute. Set 'result' for return value, 'image' for auto-saved images."
        ),
    ) -> Dict[str, Any]:
        """
        Execute Python code with direct access to microscope objects.

        Available objects in scope:
        - microscope: Main Microscope instance
        - stage: microscope.stage (shortcut)
        - camera: microscope.camera (shortcut)
        - live_controller: microscope.live_controller (shortcut)
        - objective_store: microscope.objective_store (shortcut)
        - multipoint_controller: MultiPointController (if available)
        - scan_coordinates: ScanCoordinates (if available)
        - np: numpy module

        Special variables:
        - result: Set this to return data (will be JSON serialized)
        - image: Set to ndarray to auto-save and return image path

        Example:
            code = '''
            pos = stage.get_pos()
            result = {'x': pos.x_mm, 'y': pos.y_mm}
            '''

        Example with image:
            code = '''
            image = camera.read_frame()
            result = f"Acquired {image.shape}"
            '''
        """
        # Security check
        if not self._python_exec_enabled:
            return {
                "error": "python_exec is disabled. Enable it in the GUI first for security.",
                "enabled": False,
            }

        import numpy as np
        import os
        import tempfile

        # Build execution namespace with microscope objects
        local_vars = {
            "microscope": self.microscope,
            "stage": self.microscope.stage,
            "camera": self.microscope.camera,
            "live_controller": self.microscope.live_controller,
            "objective_store": self.microscope.objective_store,
            "multipoint_controller": self.multipoint_controller,
            "scan_coordinates": self.scan_coordinates,
            "gui": self.gui,
            "np": np,
            "result": None,
            "image": None,
        }

        try:
            # Create a restricted builtins dict - exclude dangerous recursive execution functions
            # while keeping useful ones for microscope scripting
            # Note: __builtins__ can be a dict (main module) or module (imported modules)
            builtins_dict = __builtins__ if isinstance(__builtins__, dict) else vars(__builtins__)
            safe_builtins = {
                k: v
                for k, v in builtins_dict.items()
                if k
                not in (
                    "eval",
                    "exec",
                    "compile",
                    "__import__",
                    "open",  # Disabled; use tifffile/numpy or set 'image' variable for auto-save
                    "input",
                    "breakpoint",
                )
            }
            # Add back controlled imports
            safe_builtins["__import__"] = lambda name, *args, **kwargs: (
                __import__(name, *args, **kwargs)
                if name in ("numpy", "math", "time", "datetime", "json", "os.path")
                else (_ for _ in ()).throw(ImportError(f"Import of '{name}' not allowed"))
            )

            exec(code, {"__builtins__": safe_builtins, "np": np}, local_vars)

            response = {}

            # Handle result
            result = local_vars.get("result")
            if result is not None:
                # Try to serialize, fall back to str
                try:
                    json.dumps(result)  # Test if serializable
                    response["result"] = result
                except (TypeError, ValueError):
                    response["result"] = str(result)

            # Handle image auto-save
            img = local_vars.get("image")
            if img is not None and isinstance(img, np.ndarray):
                try:
                    import tifffile

                    path = os.path.join(tempfile.gettempdir(), "claude_microscope_image.tiff")
                    tifffile.imwrite(path, img)
                    response["image_path"] = path
                except ImportError:
                    # Fallback to numpy
                    path = os.path.join(tempfile.gettempdir(), "claude_microscope_image.npy")
                    np.save(path, img)
                    response["image_path"] = path

                response["image_shape"] = list(img.shape)
                response["image_dtype"] = str(img.dtype)

            return response

        except Exception as e:
            self._log.error(f"python_exec failed: {e}")
            import traceback

            self._log.error(traceback.format_exc())
            raise RuntimeError(f"python_exec failed: {str(e)}") from e

    @schema_method
    def _cmd_get_python_exec_status(self) -> Dict[str, Any]:
        """Check if python_exec is currently enabled."""
        return {"enabled": self._python_exec_enabled}

    def set_python_exec_enabled(self, enabled: bool):
        """
        Enable or disable python_exec command.

        This method should be called from the GUI (e.g., checkbox toggle).
        python_exec is disabled by default for security - users must
        explicitly enable it.

        Args:
            enabled: True to enable python_exec, False to disable.
        """
        self._python_exec_enabled = enabled
        if enabled:
            self._log.warning("python_exec has been ENABLED via GUI")
        else:
            self._log.info("python_exec has been disabled via GUI")


def send_command(
    command: str,
    params: Optional[Dict[str, Any]] = None,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    timeout: float = 30.0,
) -> Dict[str, Any]:
    """
    Send a command to the microscope control server.

    This is a helper function for testing or simple scripts.

    Args:
        command: Command name to execute
        params: Command parameters
        host: Server host
        port: Server port
        timeout: Socket timeout in seconds

    Returns:
        Server response as a dictionary
    """
    request = {"command": command, "params": params or {}}

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect((host, port))
        sock.sendall((json.dumps(request) + "\n").encode("utf-8"))

        # Receive response
        buffer = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buffer += chunk
            if len(buffer) > MAX_BUFFER_SIZE:
                raise ValueError("Response too large")
            if b"\n" in buffer:
                break

        return json.loads(buffer.decode("utf-8").strip())
