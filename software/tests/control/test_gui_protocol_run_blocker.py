"""The window's answer to MultiPointController.protocol_run_blocker: from a fluidics protocol's Start to its end no
acquisition starts but the protocol's own imaging rounds. Called unbound on a stand-in: no window is built."""

from types import SimpleNamespace

from control.gui_hcs import HighContentScreeningGui


def _gui(widget):
    return SimpleNamespace(fluidicsProtocolWidget=widget)


def test_a_start_is_refused_while_a_protocol_run_is_active():
    gui = _gui(SimpleNamespace(is_run_active=lambda: True))

    assert HighContentScreeningGui._protocol_run_start_blocker(gui) == "a fluidics protocol run is in progress"


def test_a_start_is_allowed_when_no_protocol_run_is_active():
    gui = _gui(SimpleNamespace(is_run_active=lambda: False))

    assert HighContentScreeningGui._protocol_run_start_blocker(gui) is None


def test_a_start_is_allowed_on_a_system_without_fluidics():
    assert HighContentScreeningGui._protocol_run_start_blocker(_gui(None)) is None
