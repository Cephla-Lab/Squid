"""A progress bar update must not paint the rest of its window synchronously.

QProgressBar.setValue calls repaint(), and a synchronous repaint paints every widget of the window that waits for a
paint, an OpenGL canvas included. The multipoint tabs set their bar once per FOV, so the mosaic view's canvas was
painted once per FOV, outside the event loop's own coalescing of paints.
"""

from qtpy.QtWidgets import QProgressBar, QVBoxLayout, QWidget

from control.widgets.progress_bar import DeferredRepaintProgressBar


class _Canary(QWidget):
    """Counts its paints: stands in for the mosaic view's GL canvas."""

    def __init__(self):
        super().__init__()
        self.paints = 0
        self.setMinimumSize(100, 100)

    def paintEvent(self, event):  # noqa: N802 (Qt naming)
        self.paints += 1


def _window(qtbot, bar):
    window = QWidget()
    layout = QVBoxLayout(window)
    canary = _Canary()
    layout.addWidget(canary)
    layout.addWidget(bar)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    bar.setMaximum(21)
    bar.setValue(0)
    qtbot.wait(50)  # the first paints
    canary.window_ref = window  # qtbot holds widgets weakly
    return canary


def _sync_paints_of_the_window_during(canary, update):
    canary.update()  # the canvas waits for a paint, as after a tile
    before = canary.paints
    update()
    return canary.paints - before


def test_a_plain_progress_bar_paints_its_window_inside_set_value(qtbot):
    """The Qt behaviour this works around: if it changes, DeferredRepaintProgressBar is no longer needed."""
    bar = QProgressBar()
    canary = _window(qtbot, bar)
    assert _sync_paints_of_the_window_during(canary, lambda: bar.setValue(3)) == 1


class _PaintRecordingBar(DeferredRepaintProgressBar):
    def __init__(self):
        super().__init__()
        self.painted_values = []

    def paintEvent(self, event):  # noqa: N802 (Qt naming)
        self.painted_values.append(self.value())
        super().paintEvent(event)


def test_the_deferred_progress_bar_leaves_the_paint_to_the_event_loop(qtbot):
    bar = _PaintRecordingBar()
    canary = _window(qtbot, bar)
    assert _sync_paints_of_the_window_during(canary, lambda: bar.setValue(3)) == 0
    assert _sync_paints_of_the_window_during(canary, lambda: bar.setMaximum(42)) == 0
    assert _sync_paints_of_the_window_during(canary, lambda: bar.setRange(0, 10)) == 0
    assert _sync_paints_of_the_window_during(canary, bar.reset) == 0
    assert bar.value() == bar.minimum() - 1  # reset() did reset
    assert bar.updatesEnabled()

    # The bar still shows each value: the event loop paints it.
    bar.painted_values.clear()
    bar.setValue(7)
    assert bar.value() == 7 and bar.painted_values == []
    qtbot.waitUntil(lambda: bar.painted_values[-1:] == [7])
