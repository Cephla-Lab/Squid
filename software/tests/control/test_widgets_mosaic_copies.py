"""Squid asks the user to remove local copies of mosaics when they take a lot of disk, and removes only what the
user selected and confirmed."""

import threading

import pytest
from qtpy.QtWidgets import QMessageBox

import control._def
import control.widgets_mosaic_copies as widgets_mosaic_copies
from control.core.mosaic_copies import FOLDER_MISSING, IN_FOLDER, CopyInUse, MosaicCopy
from control.core.mosaic_record import local_record_path
from control.widgets_mosaic_copies import ASK_AGAIN_AFTER_BYTES, GB, MosaicCopiesDialog, MosaicCopiesKeeper


@pytest.fixture
def history(tmp_path):
    return tmp_path / "history"


def _copy_file(history, entry_id, size=1024**2):
    path = local_record_path(history, entry_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    return path


@pytest.fixture
def answers(monkeypatch):
    """What the user is asked; answers["yes"] is what they say."""
    asked = {"yes": True, "texts": []}

    def question(parent, title, text, *args, **kwargs):
        asked["texts"].append(text)
        return QMessageBox.Yes if asked["yes"] else QMessageBox.No

    monkeypatch.setattr(QMessageBox, "question", question)
    return asked


# --- When the user is asked ---


@pytest.fixture
def keeper(qtbot, history, monkeypatch):
    state = {"total": 0, "busy": False}
    monkeypatch.setattr(widgets_mosaic_copies, "total_size", lambda directory: state["total"])
    keeper = MosaicCopiesKeeper(history, busy=lambda: state["busy"], in_use=set)
    keeper.state = state
    keeper.asked = []
    monkeypatch.setattr(keeper, "show_dialog", lambda: keeper.asked.append(state["total"]))

    def look(total):
        state["total"] = total
        with qtbot.waitSignal(keeper._events.checked, timeout=5000):
            keeper.check()

    keeper.look = look
    yield keeper
    keeper.shutdown()


def test_the_user_is_asked_at_100_gb_and_not_below():
    assert control._def.MOSAIC_LOCAL_COPIES_ASK_ABOVE_GB == 100.0


def test_asked_at_the_limit_once_and_again_when_much_more_is_there(keeper):
    keeper.look(100 * GB - 1)
    assert keeper.asked == []
    keeper.look(100 * GB)
    keeper.look(100 * GB)
    keeper.look(100 * GB + ASK_AGAIN_AFTER_BYTES - 1)
    assert keeper.asked == [100 * GB], "left as it is: not asked after every acquisition"
    keeper.look(100 * GB + ASK_AGAIN_AFTER_BYTES)
    assert len(keeper.asked) == 2


def test_asked_again_when_it_was_below_the_limit_in_between(keeper):
    for total in (101, 90, 101):
        keeper.look(total * GB)
    assert len(keeper.asked) == 2


def test_not_asked_during_an_acquisition_but_afterwards(keeper):
    keeper.state["busy"] = True
    keeper.look(120 * GB)
    assert keeper.asked == [] and keeper._timer.isActive()
    keeper.state["busy"] = False
    keeper.look(120 * GB)
    assert keeper.asked == [120 * GB]


def test_a_limit_of_0_asks_nothing(keeper, monkeypatch):
    monkeypatch.setattr(control._def, "MOSAIC_LOCAL_COPIES_ASK_ABOVE_GB", 0)
    keeper.state["total"] = 500 * GB
    keeper.check()
    assert not keeper._checking and keeper.asked == []


def test_nothing_is_asked_after_shutdown(keeper):
    keeper.shutdown()
    keeper.check()
    keeper.check_in(0)
    assert not keeper._checking and not keeper._timer.isActive()


def test_the_window_opens_over_the_limit_holds_nothing_up_and_selects_nothing(qtbot, history, monkeypatch):
    paths = [_copy_file(history, entry_id) for entry_id in ("a", "b")]
    monkeypatch.setattr(control._def, "MOSAIC_LOCAL_COPIES_ASK_ABOVE_GB", 1 / 1024)
    keeper = MosaicCopiesKeeper(history, busy=lambda: False, in_use=set)
    keeper.check_in(0)
    qtbot.waitUntil(lambda: keeper.dialog is not None and keeper.dialog.table.rowCount() == 2, timeout=5000)
    dialog = keeper.dialog
    qtbot.addWidget(dialog)
    assert dialog.isVisible() and not dialog.isModal()
    assert "over the limit" in dialog.header.text()
    assert dialog.selected_copies() == [] and not dialog.remove_button.isEnabled()
    dialog.close_button.click()
    assert not dialog.isVisible() and all(path.exists() for path in paths)
    keeper.shutdown()


# --- The window ---


@pytest.fixture
def dialog(qtbot, history):
    in_use = set()
    dialog = MosaicCopiesDialog(history, lambda: in_use)
    dialog.running = in_use
    qtbot.addWidget(dialog)
    yield dialog
    dialog.shutdown()


def _load(dialog, qtbot):
    """Until both passes are in."""
    generation = dialog._generation + 1
    dialog.reload()
    qtbot.waitUntil(
        lambda: dialog._generation == generation
        and dialog._loaded
        and all(copy.elsewhere != "not_checked" for copy in dialog._copies),
        timeout=5000,
    )


def _row(dialog, entry_id):
    rows = range(dialog.table.rowCount())
    return next(row for row in rows if dialog.table.item(row, 0).data(dialog._ROLE_ID) == entry_id)


def test_only_what_was_selected_and_confirmed_is_removed(qtbot, dialog, history, answers):
    paths = {entry_id: _copy_file(history, entry_id) for entry_id in ("a", "b", "c")}
    _load(dialog, qtbot)
    dialog.table.selectRow(_row(dialog, "b"))
    assert dialog.status.text() == "1 selected, 1.0 MB; 2.0 MB would stay"

    answers["yes"] = False
    dialog.remove_button.click()
    assert len(answers["texts"]) == 1 and not dialog._removing and paths["b"].exists()

    answers["yes"] = True
    dialog.remove_button.click()
    qtbot.waitUntil(lambda: dialog.table.rowCount() == 2, timeout=5000)
    assert [paths[entry_id].exists() for entry_id in ("a", "b", "c")] == [True, False, True]
    assert dialog.status.text() == "Removed the copies of 1 acquisition."


def test_the_last_mosaic_of_an_acquisition_is_said_to_be_that():
    text = widgets_mosaic_copies.confirm_text(
        [MosaicCopy("a", "whole", 2 * GB, elsewhere=IN_FOLDER), MosaicCopy("b", "last", GB, elsewhere=FOLDER_MISSING)]
    )
    assert "2 acquisitions (3.0 GB)" in text and "For 1 of them" in text
    assert "• last" in text and "• whole" not in text
    assert "For" not in widgets_mosaic_copies.confirm_text([MosaicCopy("a", "whole", GB, elsewhere=IN_FOLDER)])


def test_one_in_use_cannot_be_selected(qtbot, dialog, history):
    _copy_file(history, "running")
    _copy_file(history, "over")
    dialog.running.add("running")
    _load(dialog, qtbot)
    dialog.table.selectAll()
    assert [copy.entry_id for copy in dialog.selected_copies()] == ["over"]
    assert dialog.table.item(_row(dialog, "running"), 3).text() == "In use"


def test_one_whose_acquisition_began_since_the_list_was_read_stays(qtbot, dialog, history, answers):
    path = _copy_file(history, "a")
    _load(dialog, qtbot)
    dialog.table.selectAll()
    dialog.running.add("a")
    dialog.remove_button.click()
    qtbot.waitUntil(lambda: "Not removed: a (it is in use)." in dialog.status.text(), timeout=5000)
    assert path.exists()


def test_the_others_go_when_one_cannot(qtbot, dialog, history, answers, monkeypatch):
    for entry_id in ("a", "b", "c"):
        _copy_file(history, entry_id)
    _load(dialog, qtbot)
    remove = widgets_mosaic_copies.remove_copy

    def refusing(directory, entry_id):
        if entry_id == "a":
            raise CopyInUse(entry_id)
        remove(directory, entry_id)

    monkeypatch.setattr(widgets_mosaic_copies, "remove_copy", refusing)
    dialog.table.selectAll()
    dialog.remove_button.click()
    qtbot.waitUntil(lambda: dialog.table.rowCount() == 1, timeout=5000)
    assert dialog.status.text() == "Removed the copies of 2 acquisitions. Not removed: a (it is in use)."


def test_a_folder_that_is_slow_to_answer_holds_up_neither_the_list_nor_the_selection(
    qtbot, dialog, history, monkeypatch
):
    for entry_id in ("a", "b"):
        _copy_file(history, entry_id)
    answer = threading.Event()
    monkeypatch.setattr(widgets_mosaic_copies, "copy_elsewhere", lambda copy, offline: answer.wait(10) and IN_FOLDER)
    dialog.reload()
    qtbot.waitUntil(lambda: dialog.table.rowCount() == 2, timeout=5000)
    assert dialog.table.item(0, 3).text() == "Checking…"
    dialog.table.selectRow(_row(dialog, "b"))
    answer.set()
    qtbot.waitUntil(lambda: dialog.table.item(0, 3).text() == "Yes", timeout=5000)
    assert [copy.entry_id for copy in dialog.selected_copies()] == ["b"], "the selection stays"


def test_sizes_sort_as_numbers(qtbot, dialog, history):
    for entry_id, size in (("a", 9 * 1024**2), ("b", 10 * 1024**2), ("c", 1024**2)):
        _copy_file(history, entry_id, size)
    _load(dialog, qtbot)
    dialog.table.sortItems(2)
    assert [dialog.table.item(row, 0).text() for row in range(3)] == ["c", "a", "b"]
