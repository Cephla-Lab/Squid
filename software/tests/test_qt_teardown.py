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


# What one test leaves for the test after it: a test cannot look at its own widget after its own teardown.
_FOR_THE_TEST_AFTER = {}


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
    _FOR_THE_TEST_AFTER["widget"] = alive


def test_the_widget_of_the_test_above_is_let_go_once_its_teardown_is_over():
    alive = _FOR_THE_TEST_AFTER.get("widget")
    if alive is None:
        pytest.skip("looks at what the test above it left; run the two together")
    gc.collect()
    assert alive() is None, "the widget of a finished test is still held: every test's widgets would stay"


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


def test_pytest_qt_is_not_given_a_widget_that_qt_has_deleted(qtbot):
    # As when a test puts a registered widget into a parent that goes away: Qt deletes the widget with its
    # parent, and only the Python object is left. pytest-qt cannot close that one (RuntimeError). The parent
    # may go before the widgets are taken hold of, or after.
    first_parent, second_parent = QWidget(), QWidget()
    deleted_before = _WidgetInAReferenceCycle()
    deleted_before.setParent(first_parent)
    deleted_after = _WidgetInAReferenceCycle()
    deleted_after.setParent(second_parent)
    still_there = _WidgetInAReferenceCycle()
    qtbot.addWidget(still_there)
    item = types.SimpleNamespace(
        qt_widgets=[(weakref.ref(widget), None) for widget in (deleted_before, deleted_after, still_there)]
    )

    del first_parent
    _hold_the_widgets_qtbot_has(item)
    del second_parent

    assert [widget() for widget, _ in item.qt_widgets] == [None, None, still_there]


def test_a_widget_that_qt_deletes_after_the_test_returned_does_not_fail_the_teardown(qtbot):
    # The parent goes in a queued callback, which runs when pytest-qt processes events after this function.
    # The check is this test's own teardown: pytest-qt must not call close() on the deleted widget there.
    holder = types.SimpleNamespace(parent=QWidget())
    widget = _WidgetInAReferenceCycle()
    widget.setParent(holder.parent)
    qtbot.addWidget(widget)
    QTimer.singleShot(0, lambda: setattr(holder, "parent", None))
