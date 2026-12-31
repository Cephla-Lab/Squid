from control.widgets import _browse_start_dir


def test_opens_in_the_path_already_shown(tmp_path):
    assert _browse_start_dir(str(tmp_path)) == str(tmp_path)


def test_falls_back_to_the_nearest_existing_parent(tmp_path):
    assert _browse_start_dir(str(tmp_path / "gone" / "deeper")) == str(tmp_path)


def test_empty_path_leaves_the_choice_to_the_dialog():
    assert _browse_start_dir("") == ""
    assert _browse_start_dir("   ") == ""
