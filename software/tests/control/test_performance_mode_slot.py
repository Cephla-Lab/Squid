"""The window's slot that switches performance mode for a caller on another thread (the Core Service's REST server).

The real method, with a stand-in for the window (building the whole window in a test leaves threads behind).
"""

import types

from qtpy.QtWidgets import QPushButton

import control._def  # noqa: F401 - loads the configuration (the import of the window needs it)
import control.gui_hcs


def _window(qtbot, live_only=False):
    button = QPushButton("Enable Performance Mode")
    button.setCheckable(True)
    qtbot.addWidget(button)
    seen = []
    window = types.SimpleNamespace(
        live_only_mode=live_only,
        performanceModeToggle=button,
        togglePerformanceMode=lambda: seen.append(button.isChecked()),
        log=types.SimpleNamespace(
            error=lambda *a, **k: seen.append("error"), exception=lambda *a, **k: seen.append("exception")
        ),
    )
    return window, button, seen


def test_the_slot_switches_as_a_click_on_the_button_does(qtbot):
    """setChecked() alone only changes how the button looks: the window acts on the button's click."""
    window, button, seen = _window(qtbot)

    control.gui_hcs.HighContentScreeningGui.set_performance_mode(window, True)
    assert button.isChecked() and seen == [True]

    control.gui_hcs.HighContentScreeningGui.set_performance_mode(window, False)
    assert not button.isChecked() and seen == [True, False]


def test_the_live_only_window_has_no_performance_mode_to_switch(qtbot):
    window, button, seen = _window(qtbot, live_only=True)
    del window.performanceModeToggle  # the live-only window never builds the button

    control.gui_hcs.HighContentScreeningGui.set_performance_mode(window, True)

    assert seen == ["error"]
