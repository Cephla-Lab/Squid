"""Agent session: one driver of the microscope at a time, the agent or a human.

No Qt here. The control server asks the session for admission before each command, the GUI listens to it, and the
terminal console asks it before each line. With no session (state "none") everything is admitted as before.
"""

import contextlib
import threading
import uuid
from datetime import datetime, timezone
from enum import Enum
from typing import Callable, Dict, List, Optional, Sequence

import squid.logging


class SessionState(str, Enum):
    NONE = "none"
    AGENT = "agent"
    STOPPING = "stopping"
    HUMAN = "human"


SESSION_COMMANDS = frozenset({"begin_agent_session", "take_over", "hand_back", "end_agent_session"})
REFUSAL_STOPPING = "a stop is in progress"
REFUSAL_HUMAN = "a human is driving"
REFUSAL_AGENT_DRIVES = "the agent is driving"
REFUSAL_HAND_BACK = "the control goes to the agent"
REFUSAL_NOT_NOW = "this is not the agent session of now"


# The state from which the agent can get the control, and the refusal text in another state.
_GIVE_CONTROL_FROM = {
    "begin": (SessionState.NONE, "a session exists"),
    "hand_back": (SessionState.HUMAN, "no human is driving"),
}


class AgentSessionRefused(RuntimeError):
    """The session does not allow this now. The text says why."""


def is_read_command(command: str) -> bool:
    return command == "ping" or command.startswith("get_")


def _read_hardware(what: str, read: Callable[[], object]):
    """One value from the hardware for a snapshot, or None if the hardware does not give it. A handover records
    what it can read; it does not wait for, or fail on, one value."""
    try:
        return read()
    except Exception:
        squid.logging.get_logger(__name__).exception(f"Could not read {what} for the handover snapshot")
        return None


def snapshot_microscope(microscope, with_position: bool = True) -> dict:
    """The microscope state that a handover records. with_position=False reads no stage position (the stage may be
    busy under another thread). A value that the hardware does not give is None."""
    pos = _read_hardware("the stage position", microscope.stage.get_pos) if with_position else None
    channel = microscope.live_controller.currentConfiguration
    return {
        "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "x_mm": pos.x_mm if pos else None,
        "y_mm": pos.y_mm if pos else None,
        "z_mm": pos.z_mm if pos else None,
        "objective": microscope.objective_store.current_objective,
        "channel": channel.name if channel is not None else None,
        "exposure_ms": _read_hardware("the exposure time", microscope.camera.get_exposure_time),
        "is_live": bool(microscope.live_controller.is_live),
    }


class AgentSession:
    def __init__(self) -> None:
        self._log = squid.logging.get_logger(self.__class__.__name__)
        self._lock = threading.Lock()
        self._state = SessionState.NONE
        self._session_id: Optional[str] = None
        self._stop_target = SessionState.HUMAN
        self._stop_cause: Optional[str] = None
        self._in_flight = 0
        self._console_in_flight = 0
        self._handing_back = False  # a hand back reads its snapshot: no console line starts
        self._waiting_for: List[str] = []
        self._unlocked_anyway = False
        self._handover_count = 0
        self._handover: Dict[str, object] = {"before": None, "after": None, "note": ""}
        self._blocker: Optional[Callable[[], Optional[str]]] = None
        self._listeners: List[Callable[[SessionState, SessionState], None]] = []

    @property
    def state(self) -> SessionState:
        return self._state

    @property
    def session_id(self) -> Optional[str]:
        return self._session_id

    @property
    def in_flight(self) -> int:
        """Action commands that the control server runs at this moment."""
        return self._in_flight

    @property
    def console_in_flight(self) -> int:
        return self._console_in_flight

    def add_listener(self, listener: Callable[[SessionState, SessionState], None]) -> None:
        """listener(old, new) after each state change, outside the lock, on the thread that made the change. A
        listener must read the current state itself: two changes from two threads can arrive in the other order."""
        self._listeners.append(listener)

    def remove_listener(self, listener: Callable[[SessionState, SessionState], None]) -> None:
        if listener in self._listeners:
            self._listeners.remove(listener)

    def set_blocker(self, blocker: Optional[Callable[[], Optional[str]]]) -> None:
        """blocker() says why the agent must not get control now, or returns None. Asked by begin and hand back."""
        self._blocker = blocker

    def _notify(self, old: SessionState, new: SessionState) -> None:
        for listener in list(self._listeners):
            try:
                listener(old, new)
            except Exception:
                self._log.exception("An agent session listener failed")

    def _refusal_to_give_control(self, kind: str, blocker_reason: Optional[str]) -> Optional[str]:
        """Why the agent cannot get the control by `kind` ("begin" or "hand_back"). Called with the lock held."""
        required_state, wrong_state_text = _GIVE_CONTROL_FROM[kind]
        if self._state is not required_state:
            return wrong_state_text
        if blocker_reason:
            return blocker_reason
        if self._in_flight > 0:
            return "a command is in progress"
        if self._console_in_flight > 0:
            return "the console is running a line"
        return None

    def _check_session_id(self, session_id: Optional[str]) -> None:
        """A client can say which session its request belongs to. A request for a session that is not the session
        of now is refused: the session ended, and a different one can have begun. Called with the lock held, in
        the block that makes the change. With no id, nothing is checked."""
        if session_id is not None and session_id != self._session_id:
            raise AgentSessionRefused(REFUSAL_NOT_NOW)

    def why_not(self, kind: str, session_id: Optional[str] = None) -> Optional[str]:
        """Why "begin" or "hand_back" would be refused at this moment, or None. It changes nothing. For a caller
        that must prepare something before the change; the change itself asks again."""
        if kind not in _GIVE_CONTROL_FROM:
            raise ValueError(f"kind must be one of {sorted(_GIVE_CONTROL_FROM)}")
        reason = self._blocker() if self._blocker is not None else None
        with self._lock:
            if session_id is not None and session_id != self._session_id:
                return REFUSAL_NOT_NOW
            return self._refusal_to_give_control(kind, reason)

    def begin(self) -> str:
        reason = self._blocker() if self._blocker is not None else None
        with self._lock:
            reason = self._refusal_to_give_control("begin", reason)
            if reason:
                raise AgentSessionRefused(reason)
            self._state = SessionState.AGENT
            self._session_id = uuid.uuid4().hex
            self._stop_cause = None
            self._waiting_for = []
            self._unlocked_anyway = False
            self._handover_count = 0
            self._handover = {"before": None, "after": None, "note": ""}
            session_id = self._session_id
        self._notify(SessionState.NONE, SessionState.AGENT)
        return session_id

    def request_stop(self, then: SessionState, cause: str, session_id: Optional[str] = None) -> SessionState:
        """Take the control from the agent. `then` is HUMAN (take over) or NONE (end). Returns the state after.
        With a session_id, the request is refused when that is not the session of now."""
        if then not in (SessionState.HUMAN, SessionState.NONE):
            raise ValueError("then must be HUMAN or NONE")
        with self._lock:
            self._check_session_id(session_id)
            old = self._state
            if old is SessionState.NONE:
                raise AgentSessionRefused("no agent session")
            if old is SessionState.HUMAN:
                return old
            self._stop_locked(then, cause)
        if old is SessionState.AGENT:
            self._notify(old, SessionState.STOPPING)
        return SessionState.STOPPING

    def _stop_locked(self, then: SessionState, cause: str) -> None:
        """The agent drives, or a stop is in progress: go to STOPPING with the target `then`. Called with the lock
        held."""
        if self._state is SessionState.AGENT:
            self._state = SessionState.STOPPING
            self._stop_target = then
            self._stop_cause = cause
            self._unlocked_anyway = False
        elif then is SessionState.NONE:  # already stopping: an end wins over a take over
            self._stop_target = SessionState.NONE
            self._stop_cause = cause

    def finish_stop(self, snapshot: Optional[dict], unlocked_anyway: bool = False) -> SessionState:
        """The stop sequence calls this when nothing of the agent is in progress any more. snapshot is None if the
        microscope state could not be read."""
        with self._lock:
            if self._state is not SessionState.STOPPING:
                return self._state
            new = self._stop_target
            self._state = new
            self._waiting_for = []
            self._unlocked_anyway = unlocked_anyway
            if new is SessionState.HUMAN:
                self._handover = {"before": snapshot, "after": None, "note": ""}
            else:
                self._clear_session()
        self._notify(SessionState.STOPPING, new)
        return new

    def hand_back(self, read_snapshot: Callable[[], dict], note: str = "", session_id: Optional[str] = None) -> None:
        """Give the control back to the agent. read_snapshot() gives the microscope state that the agent gets.
        The session calls it itself, between two locked steps: the first step sees that nothing runs and closes
        the console for new lines, the second step gives the control. So no console line changes the microscope
        after the snapshot was read. A command of the agent is refused in that time too: a human still drives.
        With a session_id, the hand back is refused when that is not the session of now."""
        reason = self._blocker() if self._blocker is not None else None
        with self._lock:
            self._check_session_id(session_id)
            if self._handing_back:
                raise AgentSessionRefused("a hand back is in progress")
            reason = self._refusal_to_give_control("hand_back", reason)
            if reason:
                raise AgentSessionRefused(reason)
            self._handing_back = True
        try:
            snapshot = read_snapshot()
        except BaseException:
            with self._lock:
                self._handing_back = False
            raise
        with self._lock:
            self._handing_back = False
            self._check_session_id(session_id)  # again, in the block that makes the change
            if self._state is not SessionState.HUMAN:  # the session ended while the snapshot was read
                raise AgentSessionRefused(_GIVE_CONTROL_FROM["hand_back"][1])
            self._state = SessionState.AGENT
            self._handover = {"before": self._handover["before"], "after": snapshot, "note": note}
            self._handover_count += 1
            self._stop_cause = None
            self._unlocked_anyway = False
        self._notify(SessionState.HUMAN, SessionState.AGENT)

    def end(self, session_id: Optional[str] = None) -> SessionState:
        """End the session. Returns the state after: NONE when a human drove, STOPPING when the agent did (the
        session then ends when its stop finishes). The state is read and changed under one lock: a stop that
        finishes on a different thread at the same moment cannot come between, and leave a human who still drives.
        With a session_id, the end is refused when that is not the session of now."""
        with self._lock:
            self._check_session_id(session_id)
            old = self._state
            if old is SessionState.NONE:
                raise AgentSessionRefused("no agent session")
            if old is SessionState.HUMAN:
                self._state = SessionState.NONE
                self._clear_session()
            else:
                self._stop_locked(SessionState.NONE, "end")
            new = self._state
        if new is not old:
            self._notify(old, new)
        return new

    def _clear_session(self) -> None:
        """Called with the lock held."""
        self._session_id = None
        self._handover = {"before": None, "after": None, "note": ""}
        self._handover_count = 0

    @contextlib.contextmanager
    def admit(self, command: str, session_id: Optional[str] = None):
        """Admission of one control-server command. A read or a session command is admitted in every state. Another
        command is refused while a stop is in progress or a human drives, and is counted while it runs. The check
        and the count are under one lock.

        session_id: the session that the client says its command belongs to. A command for a session that is not
        the session of now is refused. A session command checks its id in the call that makes its change."""
        counted = False
        if not is_read_command(command) and command not in SESSION_COMMANDS:
            with self._lock:
                self._check_session_id(session_id)
                if self._state is SessionState.STOPPING:
                    raise AgentSessionRefused(REFUSAL_STOPPING)
                if self._state is SessionState.HUMAN:
                    raise AgentSessionRefused(REFUSAL_HUMAN)
                self._in_flight += 1
                counted = True
        try:
            yield
        finally:
            if counted:
                with self._lock:
                    self._in_flight -= 1

    @contextlib.contextmanager
    def admit_console(self):
        """Admission of one line of the terminal console: refused while the agent drives, while a stop is in
        progress, and while a hand back reads its snapshot."""
        with self._lock:
            if self._state is SessionState.AGENT:
                raise AgentSessionRefused(REFUSAL_AGENT_DRIVES)
            if self._state is SessionState.STOPPING:
                raise AgentSessionRefused(REFUSAL_STOPPING)
            if self._handing_back:
                raise AgentSessionRefused(REFUSAL_HAND_BACK)
            self._console_in_flight += 1
        try:
            yield
        finally:
            with self._lock:
                self._console_in_flight -= 1

    def set_waiting_for(self, reasons: Sequence[str]) -> None:
        with self._lock:
            self._waiting_for = list(reasons)

    def status(self) -> dict:
        with self._lock:
            return {
                "state": self._state.value,
                "session_id": self._session_id,
                "commands_in_progress": self._in_flight,
                "stop_cause": self._stop_cause,
                "waiting_for": list(self._waiting_for),
                "unlocked_anyway": self._unlocked_anyway,
                "handover_count": self._handover_count,
                "handover": dict(self._handover),
            }
