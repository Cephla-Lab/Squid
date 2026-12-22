"""A progress bar whose updates are painted by the event loop."""

from contextlib import contextmanager

from qtpy.QtWidgets import QProgressBar


class DeferredRepaintProgressBar(QProgressBar):
    """QProgressBar that never repaints synchronously.

    QProgressBar.setValue (and reset, which setRange and setMaximum can call) repaint the bar at once, so that a bar
    updated from a busy GUI thread still moves. A synchronous repaint paints every widget of the window that waits
    for a paint, an OpenGL canvas included: the multipoint tabs set their bar once per FOV, and with the mosaic view
    on screen that painted its canvas once per FOV, however long the paint took and outside the event loop's
    coalescing of paints. Here the bar asks for a normal (queued) paint instead.

    Only calls made from Python go through these overrides: Qt does not call them itself."""

    @contextmanager
    def _queued_paint(self):
        if not self.updatesEnabled():  # already inside one of these, or disabled by the caller: leave it so
            yield
            return
        # repaint() does nothing while updates are disabled; enabling them again queues an update().
        self.setUpdatesEnabled(False)
        try:
            yield
        finally:
            self.setUpdatesEnabled(True)

    def setValue(self, value: int) -> None:  # noqa: N802 (Qt naming)
        with self._queued_paint():
            super().setValue(value)

    def setRange(self, minimum: int, maximum: int) -> None:  # noqa: N802
        with self._queued_paint():
            super().setRange(minimum, maximum)

    def setMinimum(self, minimum: int) -> None:  # noqa: N802
        with self._queued_paint():
            super().setMinimum(minimum)

    def setMaximum(self, maximum: int) -> None:  # noqa: N802
        with self._queued_paint():
            super().setMaximum(maximum)

    def reset(self) -> None:
        with self._queued_paint():
            super().reset()
