"""A widget that a test gave to qtbot is still there while pytest-qt tears the test down (tests/conftest.py)."""

import gc
import types
import weakref

import pytest
from qtpy.QtCore import QTimer
from qtpy.QtWidgets import QWidget

from tests.conftest import _hold_the_widgets_qtbot_has


class _WidgetInAReferenceCycle(QWidget):
    """As every pyqtgraph plot is: once nothing refers to it, only a garbage collection frees it."""

    def __init__(self):
        super().__init__()
        self.itself = self


@pytest.fixture
def survived():
    """What the test's two Qt handlers found, checked once pytest-qt has closed the widget."""
    found = []
    yield found
    assert found == [True, True], (
        "a garbage collection inside a Qt handler freed a widget that qtbot has, after the test function "
        "returned (first entry) or in the teardown (second). When the handler belongs to the widget's own "
        "objects, freeing the widget there ends the process with a segmentation fault"
    )


def test_a_widget_given_to_qtbot_outlives_collections_until_pytest_qt_has_closed_it(qtbot, survived):
    widget = _WidgetInAReferenceCycle()
    alive = weakref.ref(widget)

    def collect_inside_a_qt_handler():
        gc.collect()
        survived.append(alive() is not None)

    # pytest-qt processes events when this function has returned (the first handler runs there; the test holds
    # the widget no more), and again when it has closed the widget in the teardown (the second).
    qtbot.addWidget(widget, before_close_func=lambda _: QTimer.singleShot(0, collect_inside_a_qt_handler))
    QTimer.singleShot(0, collect_inside_a_qt_handler)


@pytest.fixture
def found_after_the_setup(qtbot):
    """Registers a widget and keeps no reference to it, as a fixture does that builds a window and hands out
    one of its parts. pytest-qt processes events when the setup is done; the handler runs there."""
    found = []
    widget = _WidgetInAReferenceCycle()
    alive = weakref.ref(widget)
    qtbot.addWidget(widget)

    def collect_inside_a_qt_handler():
        gc.collect()
        found.append(alive() is not None)

    QTimer.singleShot(0, collect_inside_a_qt_handler)
    return found


def test_a_widget_a_fixture_gave_to_qtbot_outlives_a_collection_after_the_setup(found_after_the_setup):
    assert found_after_the_setup == [True]


def test_a_widget_that_qt_has_deleted_is_not_kept(qtbot):
    # As when a test puts a registered widget into a parent that goes with the test function: Qt deletes the
    # widget with its parent, and only the Python object is left. pytest-qt cannot close that one.
    parent = QWidget()
    deleted_with_its_parent = _WidgetInAReferenceCycle()
    deleted_with_its_parent.setParent(parent)
    still_there = _WidgetInAReferenceCycle()
    qtbot.addWidget(still_there)
    item = types.SimpleNamespace(
        qt_widgets=[(weakref.ref(deleted_with_its_parent), None), (weakref.ref(still_there), None)]
    )
    del parent

    _hold_the_widgets_qtbot_has(item)

    assert item._squid_widgets_qtbot_has == [still_there]
