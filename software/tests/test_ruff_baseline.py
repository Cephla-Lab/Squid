"""tools/ruff_baseline.py: ruff may find nothing beyond ruff_baseline.json, and fixed findings leave that file.

The Lint workflow runs this file with ruff installed. The main test jobs have no ruff, so there the tests that
run the tool for real are skipped and the rest still run.
"""

import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

SOFTWARE = Path(__file__).resolve().parents[1]
REPO = SOFTWARE.parent
TOOL = SOFTWARE / "tools" / "ruff_baseline.py"
ROOT = Path("/repo/software")

OS_UNUSED = "F401 `os` imported but unused"
SYS_UNUSED = "F401 `sys` imported but unused"
JSON_UNUSED = "F401 `json` imported but unused"


@pytest.fixture(scope="module")
def tool():
    spec = importlib.util.spec_from_file_location("ruff_baseline", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _ruff(file: str, code: str, message: str, row: int, column: int = 8) -> dict:
    """One finding as `ruff check --output-format json` prints it (ruff 0.15.20)."""
    return {
        "cell": None,
        "code": code,
        "end_location": {"column": column + 2, "row": row},
        "filename": str(ROOT / file),
        "fix": None,
        "location": {"column": column, "row": row},
        "message": message,
        "name": "unused-import",
        "noqa_row": row,
        "severity": "error",
        "url": "https://docs.astral.sh/ruff/rules/unused-import",
    }


def _summary(new: list) -> list:
    return [(item.file, item.key, item.extra, [finding.where for finding in item.found]) for item in new]


def test_a_new_finding_in_a_file_that_already_has_findings_is_reported(tool):
    baseline = {"control/widgets.py": [OS_UNUSED]}
    now = tool.findings(
        [
            _ruff("control/widgets.py", "F401", "`os` imported but unused", row=3),
            _ruff("control/widgets.py", "F401", "`json` imported but unused", row=4),
        ],
        ROOT,
    )

    new, fixed = tool.compare(baseline, now)

    assert _summary(new) == [("control/widgets.py", JSON_UNUSED, 1, ["4:8"])]
    assert fixed == {}


def test_a_finding_that_only_moved_to_other_lines_is_not_new(tool):
    def redefinition(first_row: int, row: int) -> dict:
        message = f"Redefinition of unused `microcontroller` from line {first_row}: `microcontroller` redefined here"
        return _ruff("control/gui_hcs.py", "F811", message, row=row)

    baseline = tool.as_baseline(tool.findings([redefinition(110, 240)], ROOT))
    moved = tool.findings([redefinition(131, 261)], ROOT)

    assert tool.compare(baseline, moved) == ([], {})


def test_the_report_gives_the_line_numbers_ruff_gave(tool):
    message = "Redefinition of unused `microcontroller` from line 110: `microcontroller` redefined here"
    now = tool.findings([_ruff("control/gui_hcs.py", "F811", message, row=240, column=9)], ROOT)

    new, fixed = tool.compare({}, now)

    assert f"control/gui_hcs.py:240:9: F811 {message}" in tool.report(new, fixed, "python tools/ruff_baseline.py")


def test_one_more_of_a_finding_the_file_already_repeats_is_reported(tool):
    message = "f-string without any placeholders"
    baseline = {"tools/stitcher.py": [f"F541 {message}", f"F541 {message}"]}
    now = tool.findings([_ruff("tools/stitcher.py", "F541", message, row=row, column=11) for row in (3, 8, 12)], ROOT)

    new, fixed = tool.compare(baseline, now)

    assert _summary(new) == [("tools/stitcher.py", f"F541 {message}", 1, ["3:11", "8:11", "12:11"])]
    assert fixed == {}


def test_a_finding_that_is_gone_is_reported_as_fixed(tool):
    baseline = {"a.py": [OS_UNUSED, SYS_UNUSED]}
    now = tool.findings([_ruff("a.py", "F401", "`sys` imported but unused", row=2)], ROOT)

    assert tool.compare(baseline, now) == ([], {"a.py": [OS_UNUSED]})


def test_pruning_drops_what_is_fixed_and_adds_nothing(tool):
    baseline = {
        "a.py": [OS_UNUSED, SYS_UNUSED],
        "b.py": ["F841 Local variable `ret` is assigned to but never used"],
    }
    now = tool.findings(
        [
            _ruff("a.py", "F401", "`sys` imported but unused", row=2),
            _ruff("a.py", "F401", "`json` imported but unused", row=3),
        ],
        ROOT,
    )

    assert tool.pruned(baseline, now) == {"a.py": [SYS_UNUSED]}


def test_moving_takes_the_findings_of_a_renamed_file_to_its_new_name(tool):
    baseline = {"old.py": [OS_UNUSED, SYS_UNUSED], "other.py": [JSON_UNUSED]}
    now = tool.findings(
        [
            _ruff("new.py", "F401", "`os` imported but unused", row=1),
            _ruff("new.py", "F401", "`sys` imported but unused", row=2),
            _ruff("other.py", "F401", "`json` imported but unused", row=1),
        ],
        ROOT,
    )

    after, moves = tool.moved(baseline, now, "old.py", "new.py")

    assert after == {"new.py": [OS_UNUSED, SYS_UNUSED], "other.py": [JSON_UNUSED]}
    assert moves == [(OS_UNUSED, OS_UNUSED), (SYS_UNUSED, SYS_UNUSED)]
    assert tool.compare(after, now) == ([], {})


def test_moving_does_not_accept_a_finding_the_old_file_never_had(tool):
    baseline = {"old.py": [OS_UNUSED]}
    now = tool.findings(
        [
            _ruff("new.py", "F401", "`os` imported but unused", row=1),
            _ruff("new.py", "F401", "`json` imported but unused", row=2),
        ],
        ROOT,
    )

    after, _ = tool.moved(baseline, now, "old.py", "new.py")
    new, fixed = tool.compare(after, now)

    assert after == {"new.py": [OS_UNUSED]}
    assert _summary(new) == [("new.py", JSON_UNUSED, 1, ["2:8"])]
    assert fixed == {}


def test_moving_part_of_a_file_leaves_the_findings_that_stayed(tool):
    baseline = {"big.py": [OS_UNUSED, SYS_UNUSED]}
    now = tool.findings(
        [
            _ruff("big.py", "F401", "`os` imported but unused", row=1),
            _ruff("part.py", "F401", "`sys` imported but unused", row=1),
        ],
        ROOT,
    )

    after, moves = tool.moved(baseline, now, "big.py", "part.py")

    assert after == {"big.py": [OS_UNUSED], "part.py": [SYS_UNUSED]}
    assert moves == [(SYS_UNUSED, SYS_UNUSED)]


def test_a_finding_the_old_file_still_has_is_not_moved(tool):
    # Code that was copied, not moved: the copy is a new finding.
    baseline = {"a.py": [OS_UNUSED]}
    now = tool.findings(
        [_ruff(name, "F401", "`os` imported but unused", row=1) for name in ("a.py", "b.py")],
        ROOT,
    )

    after, moves = tool.moved(baseline, now, "a.py", "b.py")

    assert (after, moves) == (baseline, [])
    assert _summary(tool.compare(after, now)[0]) == [("b.py", OS_UNUSED, 1, ["1:8"])]


def test_moving_takes_no_more_of_a_repeated_finding_than_the_old_file_had(tool):
    message = "f-string without any placeholders"
    baseline = {"old.py": [f"F541 {message}", f"F541 {message}"]}
    now = tool.findings([_ruff("new.py", "F541", message, row=row) for row in (3, 8, 12)], ROOT)

    after, moves = tool.moved(baseline, now, "old.py", "new.py")
    new, fixed = tool.compare(after, now)

    assert after == {"new.py": [f"F541 {message}", f"F541 {message}"]}
    assert len(moves) == 2
    assert [(item.file, item.extra) for item in new] == [("new.py", 1)]
    assert fixed == {}


# In an __init__.py, ruff adds this advice to an unused import of one of the project's own modules.
IN_A_PACKAGE = "; consider removing, adding to `__all__`, or using a redundant alias"
OWN_UNUSED = "F401 `control.utils.format_well_id` imported but unused"


def test_a_moved_finding_may_gain_the_advice_ruff_adds_in_the_new_file(tool):
    baseline = {"control/widgets.py": [OWN_UNUSED]}
    message = f"`control.utils.format_well_id` imported but unused{IN_A_PACKAGE}"
    now = tool.findings([_ruff("control/widgets/__init__.py", "F401", message, row=1)], ROOT)

    after, moves = tool.moved(baseline, now, "control/widgets.py", "control/widgets/__init__.py")

    assert after == {"control/widgets/__init__.py": [OWN_UNUSED + IN_A_PACKAGE]}
    assert moves == [(OWN_UNUSED, OWN_UNUSED + IN_A_PACKAGE)]
    assert tool.compare(after, now) == ([], {})


def test_a_reworded_move_does_not_use_up_an_entry_that_another_finding_matches_word_for_word(tool):
    # One import three ways in a package file: at the top (package advice), in a function (no advice), in a
    # try block (availability advice). The plain finding must take the try-block entry and leave the
    # package-advice entry to the finding with the same words.
    plain = "F401 `control.utils` imported but unused"
    in_a_try = plain + "; consider using `importlib.util.find_spec` to test for availability"
    baseline = {"old/__init__.py": [plain + IN_A_PACKAGE, in_a_try]}
    now = tool.findings(
        [
            _ruff("new/__init__.py", "F401", "`control.utils` imported but unused", row=5),
            _ruff("new/__init__.py", "F401", f"`control.utils` imported but unused{IN_A_PACKAGE}", row=1),
        ],
        ROOT,
    )

    after, moves = tool.moved(baseline, now, "old/__init__.py", "new/__init__.py")

    assert after == {"new/__init__.py": [plain, plain + IN_A_PACKAGE]}
    assert set(moves) == {(in_a_try, plain), (plain + IN_A_PACKAGE, plain + IN_A_PACKAGE)}
    assert tool.compare(after, now) == ([], {})


@pytest.mark.parametrize(
    "one, other, same",
    [
        (OS_UNUSED, OS_UNUSED, True),
        (OWN_UNUSED, OWN_UNUSED + IN_A_PACKAGE, True),
        (OWN_UNUSED + IN_A_PACKAGE, OWN_UNUSED, True),
        (OS_UNUSED, SYS_UNUSED, False),
        (OS_UNUSED, OS_UNUSED + " in this module", False),
        ("F401 `os` imported but unused", "F811 `os` imported but unused", False),
        ("F821 Undefined name `a`", "F821 Undefined name `ab`", False),
    ],
)
def test_two_wordings_are_one_finding_only_when_one_adds_advice_to_the_other(tool, one, other, same):
    assert tool.same_finding(one, other) is same


def test_the_report_gives_the_move_command_when_findings_left_one_file_and_entered_another(tool):
    baseline = {"control/widgets.py": [OS_UNUSED, OWN_UNUSED]}
    now = tool.findings(
        [
            _ruff("control/widgets/__init__.py", "F401", "`os` imported but unused", row=1),
            _ruff(
                "control/widgets/__init__.py",
                "F401",
                f"`control.utils.format_well_id` imported but unused{IN_A_PACKAGE}",
                row=2,
            ),
        ],
        ROOT,
    )

    text = tool.report(*tool.compare(baseline, now), "python tools/ruff_baseline.py")

    assert "python tools/ruff_baseline.py --move control/widgets.py control/widgets/__init__.py" in text
    assert "2 findings left control/widgets.py" in text


def test_the_report_does_not_offer_a_move_for_unrelated_findings(tool):
    baseline = {"a.py": [OS_UNUSED]}
    now = tool.findings([_ruff("b.py", "F401", "`json` imported but unused", row=1)], ROOT)

    assert "--move" not in tool.report(*tool.compare(baseline, now), "python tools/ruff_baseline.py")


def test_a_baseline_with_the_same_or_fewer_entries_gained_nothing(tool):
    base = {"a.py": [OS_UNUSED, SYS_UNUSED], "b.py": [JSON_UNUSED]}

    assert tool.gained(base, base) == {}
    assert tool.gained(base, {"a.py": [SYS_UNUSED]}) == {}


def test_an_entry_the_base_did_not_list_is_gained(tool):
    base = {"a.py": [OS_UNUSED]}

    assert tool.gained(base, {"a.py": [OS_UNUSED, JSON_UNUSED]}) == {"a.py": [JSON_UNUSED]}
    assert tool.gained(base, {"a.py": [OS_UNUSED], "new.py": [SYS_UNUSED]}) == {"new.py": [SYS_UNUSED]}


def test_one_more_of_a_repeated_entry_is_gained(tool):
    twice = ["F541 f-string without any placeholders"] * 2

    assert tool.gained({"a.py": twice}, {"a.py": twice + twice[:1]}) == {"a.py": twice[:1]}


def test_an_entry_that_only_changed_file_is_not_gained(tool):
    base = {"control/widgets.py": [OS_UNUSED, OWN_UNUSED], "b.py": [JSON_UNUSED]}
    renamed = {"control/widgets/__init__.py": [OS_UNUSED, OWN_UNUSED + IN_A_PACKAGE], "b.py": [JSON_UNUSED]}

    assert tool.gained(base, renamed) == {}


def test_an_entry_beside_the_moved_ones_is_gained(tool):
    base = {"old.py": [OS_UNUSED]}

    assert tool.gained(base, {"new.py": [OS_UNUSED, SYS_UNUSED]}) == {"new.py": [SYS_UNUSED]}


PYPROJECT = (
    "[tool.black]\nline-length = 120\n\n"
    '[tool.ruff]\nline-length = 120\nextend-exclude = ["vendor", "control/dcam.py"]\n\n'
    '[tool.ruff.lint]\n# pyflakes\nselect = ["F", "E722"]\nignore = ["F405"]\n\n'
    '[tool.ruff.lint.per-file-ignores]\n"tests/**" = ["F811"]\n\n'
    "[tool.pytest.ini_options]\nx = 1\n"
)


@pytest.mark.parametrize(
    "old, new",
    [
        ("# pyflakes", "# Pyflakes: undefined names"),
        ('select = ["F", "E722"]', 'select = ["F", "E722"]  # the same rules'),
        ('select = ["F", "E722"]', 'select = ["E722", "F"]'),
        ('select = ["F", "E722"]', 'select = [\n    "F",\n    "E722",\n]'),
        ('extend-exclude = ["vendor", "control/dcam.py"]', 'extend-exclude = ["control/dcam.py", "vendor"]'),
        ("[tool.black]\nline-length = 120", "[tool.black]\nline-length = 100"),
        ("[tool.pytest.ini_options]", '[tool.ruff_unrelated]\nselect = ["E"]\n\n[tool.pytest.ini_options]'),
        ("[tool.pytest.ini_options]", '[tool.ruffian]\nselect = ["E"]\n\n[tool.pytest.ini_options]'),
    ],
    ids=[
        "comment",
        "inline comment",
        "rules reordered",
        "rules on lines of their own",
        "excludes reordered",
        "black",
        "table tool.ruff_unrelated",
        "table tool.ruffian",
    ],
)
def test_an_edit_that_leaves_the_ruff_settings_as_they_were_changes_no_rule(tool, old, new):
    edited = PYPROJECT.replace(old, new)
    assert edited != PYPROJECT

    assert tool.ruff_settings(edited, "pyproject.toml") == tool.ruff_settings(PYPROJECT, "pyproject.toml")


@pytest.mark.parametrize(
    "old, new",
    [
        ('select = ["F", "E722"]', 'select = ["F", "E722", "B018"]'),
        ('ignore = ["F405"]', "ignore = []"),
        ('"tests/**" = ["F811"]', '"tests/**" = ["F811", "F401"]'),
        ('"tests/**" = ["F811"]', '"tests/**" = ["F811"]\n"scripts/**" = ["F401"]'),
        ("[tool.ruff]\nline-length = 120", "[tool.ruff]\nline-length = 100"),
    ],
    ids=["rule selected", "ignore emptied", "per-file rule ignored", "per-file pattern added", "ruff line length"],
)
def test_an_edit_of_the_ruff_settings_is_a_rule_change(tool, old, new):
    edited = PYPROJECT.replace(old, new)
    assert edited != PYPROJECT

    assert tool.ruff_settings(edited, "pyproject.toml") != tool.ruff_settings(PYPROJECT, "pyproject.toml")


def test_a_missing_pyproject_has_no_ruff_settings_and_a_ruff_table_is_one(tool):
    without_ruff = "[tool.black]\nline-length = 120\n"

    assert tool.ruff_settings(None, "pyproject.toml") == {}
    assert tool.ruff_settings(without_ruff, "pyproject.toml") == tool.ruff_settings(None, "pyproject.toml")
    assert tool.ruff_settings(PYPROJECT, "pyproject.toml") != tool.ruff_settings(None, "pyproject.toml")


def test_a_pyproject_that_is_not_toml_stops_the_comparison_and_is_named(tool):
    with pytest.raises(SystemExit, match="pyproject.toml at HEAD is not valid TOML"):
        tool.ruff_settings("this is [not toml\n", "pyproject.toml at HEAD")


def test_without_a_toml_parser_the_comparison_stops_and_names_both(tool, monkeypatch):
    # Passing without reading the rules would let added entries through.
    monkeypatch.setitem(sys.modules, "tomllib", None)
    monkeypatch.setitem(sys.modules, "tomli", None)

    with pytest.raises(SystemExit) as stopped:
        tool.ruff_settings(PYPROJECT, "pyproject.toml")

    assert "tomllib" in str(stopped.value) and "pip install tomli" in str(stopped.value)


def test_ci_compares_the_baseline_of_a_pull_request_with_its_base():
    # On a pull request the checkout is the merge of the branch into its base, and HEAD^1 is that base. It is
    # only there when the checkout fetches two commits.
    workflow = (REPO / ".github/workflows/black.yml").read_text(encoding="utf-8")
    ruff_job = workflow[workflow.index("\n  ruff:") :]

    assert re.search(r"uses: actions/checkout@\S+\n(?:\s*#.*\n)*\s+with:\n(?:\s*#.*\n)*\s+fetch-depth: 2\n", ruff_job)
    step = re.search(r"if: github\.event_name == 'pull_request'\n\s+run: (.+)\n", ruff_job)
    assert step and step.group(1) == "python software/tools/ruff_baseline.py --added-since HEAD^1"


HASATTR = "SQ001 `hasattr` guard: make the attribute always exist, or mark a real boundary with `# noqa: SQ001` and the reason"


def test_our_own_rule_reports_each_hasattr_call_and_nothing_else(tool):
    source = (
        "import sys\n"  # 1
        "\n"
        "class Stage:\n"  # 3
        "    def speed(self, other):\n"
        "        if hasattr(self, '_speed') and not hasattr(other, 'set_max_speed'):\n"  # 5: two calls
        "            return getattr(other, 'speed', None)\n"  # 6: getattr is not this rule
        "        note = 'hasattr(x, y) in a string'  # hasattr(x, y) in a comment\n"  # 7
        "        return self.hasattr(other)\n"  # 8: a method of that name
        "\n"
        "FROZEN = hasattr(sys, 'frozen')  # noqa: SQ001 PyInstaller sets it\n"  # 10: marked
        "ALSO = hasattr(sys, 'x')  # noqa: F401\n"  # 11: another rule's mark does not cover it
    )

    found = tool.own_findings(source.encode("utf-8"), "/repo/software/control/stage.py")

    line_5 = source.splitlines()[4]
    second = line_5.index("hasattr", line_5.index("hasattr") + 1) + 1  # columns count from 1, as ruff's do
    assert [(item["code"], item["location"]["row"], item["location"]["column"]) for item in found] == [
        ("SQ001", 5, 12),
        ("SQ001", 5, second),
        ("SQ001", 11, 8),
    ]
    assert {f'{item["code"]} {item["message"]}' for item in found} == {HASATTR}
    assert {item["filename"] for item in found} == {"/repo/software/control/stage.py"}


def _own(tool, source: str) -> list:
    """(row, column, "<rule> <message>") of what our own rules find in a UTF-8 file."""
    found = tool.own_findings(source.encode("utf-8"), "/repo/software/x.py")
    return [
        (item["location"]["row"], item["location"]["column"], f'{item["code"]} {item["message"]}') for item in found
    ]


HASATTR_WITHOUT_REASON = HASATTR + ". The `# noqa: SQ001` on this line needs a reason after the code"


@pytest.mark.parametrize(
    "comment",
    [
        "# noqa: SQ001 PyInstaller sets it",
        "# noqa: F401, SQ001 PyInstaller sets it",
        "# noqa: F401 SQ001 PyInstaller sets it",
        "# NOQA:SQ001 PyInstaller sets it",
        "# type: ignore  # noqa: SQ001 PyInstaller sets it",
    ],
)
def test_a_noqa_comment_that_names_the_rule_and_gives_a_reason_marks_the_call(tool, comment):
    assert _own(tool, f"import sys\nFROZEN = hasattr(sys, 'frozen')  {comment}\n") == []


def test_a_noqa_mark_inside_a_string_is_not_a_comment(tool):
    source = "import sys\nFROZEN = hasattr(sys, '# noqa: SQ001 PyInstaller sets it')\n"

    assert _own(tool, source) == [(2, 10, HASATTR)]


def test_a_rule_named_only_in_the_reason_of_another_rules_mark_is_not_marked(tool):
    source = "import sys\nFROZEN = hasattr(sys, 'frozen')  # noqa: F401 not SQ001, because sys is re-exported\n"

    assert _own(tool, source) == [(2, 10, HASATTR)]


@pytest.mark.parametrize("comment", ["# noqa: SQ001", "# noqa: SQ001,", "# noqa: F401, SQ001 F811"])
def test_a_mark_without_a_reason_keeps_the_finding_and_says_that_the_reason_is_missing(tool, comment):
    assert _own(tool, f"import sys\nFROZEN = hasattr(sys, 'frozen')  {comment}\n") == [(2, 10, HASATTR_WITHOUT_REASON)]


def test_a_call_over_several_lines_is_marked_only_on_the_line_where_it_starts(tool):
    source = (
        "import sys\n"
        "A = hasattr(  # noqa: SQ001 PyInstaller sets it\n"  # 2: marked
        "    sys, 'frozen'\n"
        ")\n"
        "B = hasattr(\n"  # 5
        "    sys, 'frozen'  # noqa: SQ001 PyInstaller sets it\n"
        ")  # noqa: SQ001 PyInstaller sets it\n"
    )

    assert _own(tool, source) == [(5, 5, HASATTR)]


def test_our_own_rules_read_a_file_in_the_encoding_its_coding_line_names(tool):
    source = "# coding: latin-1\ncaf\u00e9 = hasattr(object, 'x')\n".encode("latin-1")

    found = tool.own_findings(source, "/repo/software/x.py")

    assert [(item["location"]["row"], item["location"]["column"]) for item in found] == [(2, 8)]


def test_a_column_counts_characters_as_ruff_does_after_text_outside_ascii(tool):
    # ruff 0.15.20 reports F821 for `nope` in the same places: 1:10 and 2:11. ast counts UTF-8 bytes there.
    source = "s = '\u00b5'; hasattr(object, 'x')\nt = '\U0001f600\u9855'; hasattr(object, 'x')\n"

    assert [(row, column) for row, column, _ in _own(tool, source)] == [(1, 10), (2, 11)]


@pytest.mark.parametrize(
    "source",
    [
        b"def broken(:\n    hasattr(a, 'b')\n",
        b"x = '\xe9'\nhasattr(a, 'b')\n",  # not UTF-8, and no coding line names another encoding
        b"x = 1\x00\nhasattr(a, 'b')\n",
    ],
    ids=["syntax error", "not utf-8", "null byte"],
)
def test_our_own_rules_leave_a_file_that_does_not_parse_to_ruff(tool, source):
    assert tool.own_findings(source, "/repo/software/x.py") == []


def test_every_rule_of_our_own_is_declared_in_pyproject(tool):
    # ruff must know the codes to keep them in `# noqa`, and a new rule then changes pyproject.toml, which is
    # what lets a pull request add that rule's findings to the baseline (--added-since).
    declared = re.search(r"^external = \[(.*)\]$", (SOFTWARE / "pyproject.toml").read_text(encoding="utf-8"), re.M)

    assert declared, "no `external = [...]` line in [tool.ruff.lint]"
    assert sorted(re.findall(r'"(\w+)"', declared.group(1))) == sorted(tool.OWN_RULES)


def test_the_baseline_file_has_one_finding_per_line_in_sorted_order(tool):
    text = tool.format_baseline({"b.py": [SYS_UNUSED, OS_UNUSED], "a.py": [JSON_UNUSED]})

    assert text == (
        "{\n"
        ' "a.py": [\n'
        '  "F401 `json` imported but unused"\n'
        " ],\n"
        ' "b.py": [\n'
        '  "F401 `os` imported but unused",\n'
        '  "F401 `sys` imported but unused"\n'
        " ]\n"
        "}\n"
    )


def test_another_ruff_version_is_refused_with_the_install_command(tool):
    assert tool.version_problem(f"ruff {tool.RUFF_VERSION}\n") is None

    problem = tool.version_problem("ruff 0.1.0\n")

    assert "0.1.0" in problem
    assert f"pip install ruff=={tool.RUFF_VERSION}" in problem


def test_ci_and_pre_commit_install_the_ruff_version_of_the_baseline(tool):
    for config in (".github/workflows/black.yml", ".pre-commit-config.yaml"):
        text = (REPO / config).read_text(encoding="utf-8")
        assert re.findall(r"ruff==([\w.]+)", text) == [tool.RUFF_VERSION], config


def test_pre_commit_formats_with_the_black_version_ci_checks_with():
    workflow = (REPO / ".github/workflows/black.yml").read_text(encoding="utf-8")
    pre_commit = (REPO / ".pre-commit-config.yaml").read_text(encoding="utf-8")

    checked_with = re.search(r'uses: psf/black@.*?\n\s+version: "([\w.]+)"', workflow, re.S).group(1)
    formatted_with = re.search(r"repo: https://github\.com/psf/black\n\s+rev: ([\w.]+)", pre_commit).group(1)

    assert formatted_with == checked_with


def test_the_pre_commit_hook_runs_on_every_commit():
    # pre-commit skips a hook chosen by `files:` when a commit only deletes files, and deleting a file is
    # one way baseline findings become fixed. `pass_filenames: false` does not make a hook run.
    pre_commit = (REPO / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    hook = pre_commit[pre_commit.index("- id: ruff-baseline") :]

    assert re.search(r"^\s+always_run: true$", hook, re.M)
    assert not re.search(r"^\s+files:", hook, re.M)


# --- The tool run for real, on a small tree --------------------------------------------------------------


def _pinned_ruff_is_installed() -> bool:
    try:
        version = subprocess.run([sys.executable, "-m", "ruff", "--version"], capture_output=True, text=True)
    except OSError:
        return False
    pinned = re.search(r'^RUFF_VERSION = "([\w.]+)"', TOOL.read_text(encoding="utf-8"), re.M) if TOOL.exists() else None
    return version.returncode == 0 and pinned is not None and version.stdout.split()[-1] == pinned.group(1)


needs_ruff = pytest.mark.skipif(not _pinned_ruff_is_installed(), reason="the pinned ruff is not installed here")


class Tree:
    """A folder with one Python file, a ruff config and a baseline, and the tool run on it."""

    def __init__(self, root: Path):
        self.root = root
        root.mkdir(exist_ok=True)
        (root / "pyproject.toml").write_text('[tool.ruff.lint]\nselect = ["F"]\n', encoding="utf-8")
        self.write_module("import os\n")
        self.write_baseline({})

    def write_module(self, source: str) -> None:
        (self.root / "mod.py").write_text(source, encoding="utf-8")

    def write_baseline(self, baseline: dict) -> None:
        (self.root / "ruff_baseline.json").write_text(json.dumps(baseline), encoding="utf-8")

    def baseline(self) -> dict:
        return json.loads((self.root / "ruff_baseline.json").read_text(encoding="utf-8"))

    def run(self, *args: str, cwd: Path = None, env: dict = None, tool: Path = TOOL) -> subprocess.CompletedProcess:
        command = [sys.executable, str(tool), "--root", str(self.root), *args]
        return subprocess.run(command, cwd=cwd, env=env, capture_output=True, encoding="utf-8")

    def git(self, *args: str) -> None:
        # Neither the hooks nor the commit signing of the machine's git configuration.
        identity = ["-c", "user.name=test", "-c", "user.email=test@example.invalid", "-c", "core.hooksPath=/dev/null"]
        subprocess.run(
            ["git", *identity, "-c", "commit.gpgsign=false", *args], cwd=self.root, check=True, capture_output=True
        )


@pytest.fixture
def tree(tmp_path):
    return Tree(tmp_path)


@pytest.fixture
def committed(tree):
    """A git repository whose first commit holds mod.py with one finding and a baseline that lists it."""
    tree.write_baseline({"mod.py": [OS_UNUSED]})
    tree.git("init", "-q")
    tree.git("add", ".")
    tree.git("commit", "-q", "-m", "first")
    return tree


def test_a_baseline_that_gained_nothing_since_a_revision_passes(committed):
    committed.write_baseline({})  # pruned

    result = committed.run("--added-since", "HEAD")

    assert result.returncode == 0, result.stdout + result.stderr


def test_an_entry_added_to_the_baseline_since_a_revision_fails_and_is_named(committed):
    # What --rewrite, or an edit by hand, does with a new finding.
    committed.write_baseline({"mod.py": [OS_UNUSED, JSON_UNUSED]})

    result = committed.run("--added-since", "HEAD")

    assert result.returncode == 1
    assert f"mod.py: {JSON_UNUSED}" in result.stdout
    assert OS_UNUSED not in result.stdout


def test_an_entry_that_moved_to_another_file_since_a_revision_passes(committed):
    committed.write_baseline({"renamed.py": [OS_UNUSED]})

    result = committed.run("--added-since", "HEAD")

    assert result.returncode == 0, result.stdout + result.stderr


def test_added_entries_pass_when_the_ruff_rules_changed_with_them(committed):
    committed.write_baseline({"mod.py": [OS_UNUSED, "E722 Do not use bare `except`"]})
    (committed.root / "pyproject.toml").write_text('[tool.ruff.lint]\nselect = ["F", "E722"]\n', encoding="utf-8")

    result = committed.run("--added-since", "HEAD")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "the ruff rules in pyproject.toml changed" in result.stdout


def test_added_entries_fail_when_pyproject_only_gained_a_comment(committed):
    committed.write_baseline({"mod.py": [OS_UNUSED, JSON_UNUSED]})
    (committed.root / "pyproject.toml").write_text(
        '[tool.ruff.lint]\nselect = ["F"]  # pyflakes, as before\n', encoding="utf-8"
    )

    result = committed.run("--added-since", "HEAD")

    assert result.returncode == 1, result.stdout + result.stderr
    assert f"mod.py: {JSON_UNUSED}" in result.stdout


def test_added_entries_pass_when_pyproject_arrives_with_ruff_rules(tree):
    # The revision has no pyproject.toml, so no ruff rules: bringing them in is a change of the rules.
    pyproject = (tree.root / "pyproject.toml").read_text(encoding="utf-8")
    (tree.root / "pyproject.toml").unlink()
    tree.git("init", "-q")
    tree.git("add", ".")
    tree.git("commit", "-q", "-m", "first")
    (tree.root / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    tree.write_baseline({"mod.py": [OS_UNUSED]})

    result = tree.run("--added-since", "HEAD")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "the ruff rules in pyproject.toml changed" in result.stdout


@pytest.mark.parametrize(
    "lost, message",
    [
        ("HEAD:ruff_baseline.json", "git could not read ./ruff_baseline.json at HEAD"),
        ("HEAD^{tree}", "git could not list ./ruff_baseline.json at HEAD"),
    ],
    ids=["the baseline's content", "the folder listing"],
)
def test_a_baseline_git_cannot_read_at_the_revision_fails(committed, lost, message):
    # The revision is known, but an object of it is gone from git's object store. That is not "the baseline
    # is not in the revision", which passes. A new repository keeps each object in a file of its own.
    name = subprocess.run(
        ["git", "rev-parse", lost], cwd=committed.root, capture_output=True, text=True, check=True
    ).stdout.strip()
    stored = committed.root / ".git" / "objects" / name[:2] / name[2:]
    stored.chmod(0o644)
    stored.unlink()
    committed.write_baseline({"mod.py": [OS_UNUSED, JSON_UNUSED]})

    result = committed.run("--added-since", "HEAD")

    assert result.returncode != 0
    assert "nothing to compare with" not in result.stdout
    assert message in result.stderr


def test_added_entries_pass_when_the_pinned_ruff_changed_with_them(tree):
    # The tool is in the repository it checks, as in Squid, and was pinned to another ruff at the first commit.
    copy = tree.root / "tools" / "ruff_baseline.py"
    copy.parent.mkdir()
    now = TOOL.read_text(encoding="utf-8")
    pin = re.search(r'^RUFF_VERSION = "[\w.]+"$', now, re.M).group(0)
    copy.write_text(now.replace(pin, 'RUFF_VERSION = "0.0.1"'), encoding="utf-8")
    tree.git("init", "-q")
    tree.git("add", ".")
    tree.git("commit", "-q", "-m", "first")
    copy.write_text(now, encoding="utf-8")
    tree.write_baseline({"mod.py": [OS_UNUSED]})

    result = tree.run("--added-since", "HEAD", tool=copy)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "the pinned ruff changed from 0.0.1" in result.stdout


def test_a_revision_git_does_not_know_fails(committed):
    # In CI: a checkout that fetched one commit has no HEAD^1. That must not pass as "nothing added".
    result = committed.run("--added-since", "HEAD^1")

    assert result.returncode == 1
    assert "git does not know the revision HEAD^1" in result.stdout


def test_a_revision_without_a_baseline_file_has_nothing_to_compare_with(tree):
    (tree.root / "ruff_baseline.json").unlink()
    tree.git("init", "-q")
    tree.git("add", ".")
    tree.git("commit", "-q", "-m", "first")
    tree.write_baseline({"mod.py": [OS_UNUSED]})

    result = tree.run("--added-since", "HEAD")

    assert result.returncode == 0, result.stdout + result.stderr


@needs_ruff
def test_a_finding_missing_from_the_baseline_fails_and_names_its_line(tree):
    result = tree.run()

    assert result.returncode == 1
    assert "mod.py:1:8: F401 `os` imported but unused" in result.stdout


@needs_ruff
def test_a_hasattr_in_product_code_is_a_finding_and_one_in_a_test_is_not(tree):
    tree.write_module("def ready(stage):\n    return hasattr(stage, 'home')\n")
    (tree.root / "tests").mkdir()
    (tree.root / "tests" / "test_mod.py").write_text("def test_it():\n    assert hasattr(object, 'x')\n")

    new = tree.run()
    tree.write_baseline({"mod.py": [HASATTR]})
    known = tree.run()
    tree.write_module("def ready(stage):\n    return hasattr(stage, 'home') and hasattr(stage, 'zero')\n")
    one_more = tree.run()

    assert new.returncode == 1
    assert f"mod.py:2:12: {HASATTR}" in new.stdout
    assert "tests/test_mod.py" not in new.stdout
    assert known.returncode == 0, known.stdout + known.stderr
    assert one_more.returncode == 1
    assert "1 new" in one_more.stdout


@needs_ruff
def test_our_own_rules_skip_the_files_ruff_is_told_to_skip(tree):
    (tree.root / "pyproject.toml").write_text(
        '[tool.ruff]\nextend-exclude = ["vendor"]\n\n[tool.ruff.lint]\nselect = ["F"]\n', encoding="utf-8"
    )
    tree.write_module("x = 1\n")
    (tree.root / "vendor").mkdir()
    (tree.root / "vendor" / "sdk.py").write_text("y = hasattr(object, 'x')\n", encoding="utf-8")

    result = tree.run()

    assert result.returncode == 0, result.stdout + result.stderr


@needs_ruff
def test_the_check_reads_a_file_in_the_encoding_its_coding_line_names(tree):
    tree.write_baseline({"mod.py": [OS_UNUSED]})
    (tree.root / "latin.py").write_bytes("# coding: latin-1\ncafé = hasattr(object, 'x')\n".encode("latin-1"))

    result = tree.run()

    assert f"latin.py:2:8: {HASATTR}" in result.stdout, result.stdout + result.stderr


@needs_ruff
def test_a_finding_in_the_baseline_passes(tree):
    tree.write_baseline({"mod.py": [OS_UNUSED]})

    result = tree.run()

    assert result.returncode == 0, result.stdout + result.stderr


@needs_ruff
def test_a_fixed_finding_fails_until_the_baseline_is_pruned(tree):
    tree.write_baseline({"mod.py": [OS_UNUSED]})
    tree.write_module("x = 1\n")

    before = tree.run()
    pruning = tree.run("--prune")
    after = tree.run()

    assert before.returncode == 1
    assert "--prune" in before.stdout
    assert pruning.returncode == 0, pruning.stdout + pruning.stderr
    assert tree.baseline() == {}
    assert after.returncode == 0, after.stdout + after.stderr


@needs_ruff
def test_pruning_does_not_accept_a_new_finding(tree):
    tree.write_baseline({"mod.py": [OS_UNUSED]})
    tree.write_module("import json\n")

    result = tree.run("--prune")

    assert result.returncode == 1
    assert "mod.py:1:8: F401 `json` imported but unused" in result.stdout
    assert tree.baseline() == {}


@needs_ruff
def test_a_syntax_error_fails(tree):
    tree.write_baseline({"mod.py": [OS_UNUSED]})
    tree.write_module("import os\n\ndef f(:\n    pass\n")

    result = tree.run()

    assert result.returncode == 1
    assert "mod.py:3:7: invalid-syntax" in result.stdout


@needs_ruff
def test_rewrite_records_the_findings_of_now(tree):
    rewriting = tree.run("--rewrite")
    after = tree.run()

    assert rewriting.returncode == 0, rewriting.stdout + rewriting.stderr
    assert tree.baseline() == {"mod.py": [OS_UNUSED]}
    assert after.returncode == 0, after.stdout + after.stderr


@needs_ruff
def test_moving_a_renamed_file_passes_the_check_and_accepts_nothing(tree):
    tree.write_baseline({"mod.py": [OS_UNUSED]})
    (tree.root / "mod.py").rename(tree.root / "renamed.py")

    before = tree.run()
    moving = tree.run("--move", "mod.py", "renamed.py")
    after = tree.run()

    assert before.returncode == 1
    assert "--move mod.py renamed.py" in before.stdout
    assert moving.returncode == 0, moving.stdout + moving.stderr
    assert tree.baseline() == {"renamed.py": [OS_UNUSED]}
    assert after.returncode == 0, after.stdout + after.stderr


@needs_ruff
def test_moving_does_not_accept_a_new_finding_in_the_new_file(tree):
    tree.write_baseline({"mod.py": [OS_UNUSED]})
    (tree.root / "mod.py").unlink()
    (tree.root / "renamed.py").write_text("import os\nimport json\n", encoding="utf-8")

    result = tree.run("--move", "mod.py", "renamed.py")

    assert result.returncode == 1
    assert "renamed.py:2:8: F401 `json` imported but unused" in result.stdout
    assert tree.baseline() == {"renamed.py": [OS_UNUSED]}


@needs_ruff
def test_a_move_that_moves_nothing_fails_and_leaves_the_baseline_file_alone(tree):
    tree.write_baseline({"mod.py": [OS_UNUSED]})
    untouched = (tree.root / "ruff_baseline.json").read_bytes()

    (tree.root / "mod.py").rename(tree.root / "renamed.py")

    result = tree.run("--move", "mod.py", "remaned.py")  # the new name mistyped

    assert result.returncode == 1
    assert "Nothing to move" in result.stdout
    assert "--prune" not in result.stdout  # pruning now would lose the findings a right move would take along
    assert (tree.root / "ruff_baseline.json").read_bytes() == untouched


@needs_ruff
def test_moving_to_a_file_git_does_not_track_yet_says_to_stage_it(tree):
    # Only tracked files are checked, so a file renamed without `git mv` is not seen until it is staged.
    tree.write_baseline({"mod.py": [OS_UNUSED]})
    tree.git("init", "-q")
    tree.git("add", ".")
    (tree.root / "mod.py").rename(tree.root / "renamed.py")

    unstaged = tree.run("--move", "mod.py", "renamed.py")
    baseline_while_unstaged = tree.baseline()
    tree.git("add", "-A")
    staged = tree.run("--move", "mod.py", "renamed.py")

    assert unstaged.returncode == 1
    assert "git add renamed.py" in unstaged.stdout
    assert baseline_while_unstaged == {"mod.py": [OS_UNUSED]}
    assert staged.returncode == 0, staged.stdout + staged.stderr
    assert tree.baseline() == {"renamed.py": [OS_UNUSED]}


@needs_ruff
def test_a_module_that_becomes_a_package_moves_with_the_wording_ruff_uses_there(tree):
    helper_unused = "F401 `helper` imported but unused"
    (tree.root / "helper.py").write_text("thing = 1\n", encoding="utf-8")
    tree.write_module("import os\nimport helper\n")
    tree.write_baseline({"mod.py": [helper_unused, OS_UNUSED]})
    (tree.root / "mod").mkdir()
    (tree.root / "mod.py").rename(tree.root / "mod" / "__init__.py")

    moving = tree.run("--move", "mod.py", "mod/__init__.py")
    after = tree.run()

    assert moving.returncode == 0, moving.stdout + moving.stderr
    assert tree.baseline() == {"mod/__init__.py": [helper_unused + IN_A_PACKAGE, OS_UNUSED]}
    assert f"    -> {helper_unused}{IN_A_PACKAGE}" in moving.stdout
    assert after.returncode == 0, after.stdout + after.stderr


@needs_ruff
def test_a_finding_in_a_file_git_does_not_track_is_ignored(tree):
    tree.write_module("x = 1\n")
    tree.git("init", "-q")
    tree.git("add", "mod.py", "pyproject.toml", "ruff_baseline.json")
    (tree.root / "scratch.py").write_text("import os\n", encoding="utf-8")

    result = tree.run()

    assert result.returncode == 0, result.stdout + result.stderr


@needs_ruff
def test_an_untracked_file_nobody_can_read_does_not_stop_the_check(tree):
    if os.geteuid() == 0:
        pytest.skip("root reads a file whatever its permissions")
    tree.write_module("import os\nready = hasattr(os, 'x')\n")
    tree.write_baseline({"mod.py": [OS_UNUSED]})
    tree.git("init", "-q")
    tree.git("add", "mod.py", "pyproject.toml", "ruff_baseline.json")
    scratch = tree.root / "scratch.py"
    scratch.write_text("ready = hasattr(object, 'x')\n", encoding="utf-8")
    scratch.chmod(0)

    result = tree.run()

    assert f"mod.py:2:9: {HASATTR}" in result.stdout, result.stderr
    assert "scratch.py" not in result.stdout
    assert result.returncode == 1


@needs_ruff
def test_a_finding_in_a_newly_staged_file_fails(tree):
    tree.write_module("x = 1\n")
    tree.git("init", "-q")
    (tree.root / "scratch.py").write_text("import os\n", encoding="utf-8")
    tree.git("add", "mod.py", "pyproject.toml", "ruff_baseline.json", "scratch.py")

    result = tree.run()

    assert result.returncode == 1
    assert "scratch.py:1:8: F401 `os` imported but unused" in result.stdout


class HookedCheckout:
    """A repository whose software/ folder is checked by this tool in a pre-commit hook, as a main checkout or
    as a linked worktree. mod.py has one finding, and the baseline lists it."""

    def __init__(self, tmp_path: Path, linked: bool):
        self.tmp = tmp_path
        self.hooks = tmp_path / "hooks"
        self.no_hooks = tmp_path / "no_hooks"
        self.hooks.mkdir()
        self.no_hooks.mkdir()
        repo = tmp_path / "repo"
        repo.mkdir()
        Tree(repo / "software").write_baseline({"mod.py": [OS_UNUSED]})
        (repo / "software" / "other.py").write_text("y = 1\n", encoding="utf-8")
        self.work = repo
        for args in (["init", "-q"], ["add", "software"], ["commit", "-q", "-m", "first"]):
            assert self.git(*args).returncode == 0
        if linked:
            self.work = tmp_path / "linked"
            assert self.git("worktree", "add", "-q", str(self.work), cwd=repo).returncode == 0
        hook = self.hooks / "pre-commit"
        command = f"exec {shlex.quote(sys.executable)} {shlex.quote(str(TOOL))} --root software"
        hook.write_text(f"#!/bin/sh\n{command}\n", encoding="utf-8")
        hook.chmod(0o755)

    def git(self, *args: str, hooks: bool = False, cwd: Path = None, env: dict = None) -> subprocess.CompletedProcess:
        identity = ["-c", "user.name=test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false"]
        command = ["git", "-c", f"core.hooksPath={self.hooks if hooks else self.no_hooks}", *identity, *args]
        return subprocess.run(command, cwd=cwd or self.work, env=env, capture_output=True, text=True)

    def write(self, name: str, source: str) -> None:
        (self.work / "software" / name).write_text(source, encoding="utf-8")


@pytest.fixture(params=["main", "linked"])
def hooked(request, tmp_path):
    return HookedCheckout(tmp_path, linked=request.param == "linked")


@needs_ruff
def test_inside_a_commit_hook_the_check_answers_as_it_does_outside(hooked):
    # git gives a hook GIT_DIR and GIT_INDEX_FILE. From a subfolder they make a git command fail (main
    # checkout) or list paths from the top of the repository (linked worktree).
    hooked.write("scratch.py", "import os\n")  # untracked, with a finding
    hooked.write("other.py", "y = 2\n")
    assert hooked.git("add", "software/other.py").returncode == 0

    commit = hooked.git("commit", "-q", "-m", "second", hooks=True)

    assert commit.returncode == 0, commit.stdout + commit.stderr


@needs_ruff
def test_a_commit_of_named_files_is_not_stopped_by_another_staged_file(hooked):
    # `git commit <path>` commits from a temporary index that holds only the named paths.
    hooked.write("staged_for_later.py", "import sys\n")
    assert hooked.git("add", "software/staged_for_later.py").returncode == 0
    hooked.write("other.py", "y = 2\n")

    commit = hooked.git("commit", "-q", "-m", "only other.py", "software/other.py", hooks=True)

    assert commit.returncode == 0, commit.stdout + commit.stderr


@needs_ruff
def test_a_new_finding_staged_in_another_index_stops_the_commit(hooked):
    index = hooked.tmp / "another_index"
    git_dir = hooked.git("rev-parse", "--absolute-git-dir").stdout.strip()
    index.write_bytes((Path(git_dir) / "index").read_bytes())
    other_index = {**os.environ, "GIT_INDEX_FILE": str(index)}
    hooked.write("new.py", "import json\n")
    assert hooked.git("add", "software/new.py", env=other_index).returncode == 0

    commit = hooked.git("commit", "-q", "-m", "new.py", hooks=True, env=other_index)

    assert commit.returncode != 0
    assert "new.py:1:8: F401 `json` imported but unused" in commit.stdout + commit.stderr


@needs_ruff
def test_the_index_of_another_repository_is_not_used(tree, tmp_path_factory):
    # Run from inside repository A with A's index in the environment, on a root that is in repository B.
    tree.write_baseline({"mod.py": [OS_UNUSED]})
    tree.git("init", "-q")
    tree.git("add", ".")
    elsewhere = Tree(tmp_path_factory.mktemp("elsewhere"))
    elsewhere.git("init", "-q")
    elsewhere.git("add", "pyproject.toml")
    environment = {**os.environ, "GIT_INDEX_FILE": str(elsewhere.root / ".git" / "index")}

    result = tree.run(cwd=elsewhere.root, env=environment)

    assert result.returncode == 0, result.stdout + result.stderr


@needs_ruff
def test_a_tracked_file_that_gitignore_matches_is_still_checked(tree):
    tree.write_module("x = 1\n")
    (tree.root / ".gitignore").write_text("cache/\n", encoding="utf-8")
    (tree.root / "cache").mkdir()
    (tree.root / "cache" / "helper.py").write_text("import os\n", encoding="utf-8")
    tree.git("init", "-q")
    tree.git("add", "mod.py", "pyproject.toml", "ruff_baseline.json", ".gitignore")
    tree.git("add", "-f", "cache/helper.py")

    result = tree.run()

    assert result.returncode == 1
    assert "cache/helper.py:1:8: F401 `os` imported but unused" in result.stdout


@pytest.fixture
def sparse_tree(tree):
    """mod.py and hidden.py each have a finding in the baseline; a sparse checkout leaves hidden.py out."""
    (tree.root / "hidden.py").write_text("import sys\n", encoding="utf-8")
    tree.write_baseline({"hidden.py": [SYS_UNUSED], "mod.py": [OS_UNUSED]})
    tree.git("init", "-q")
    tree.git("add", ".")
    tree.git("commit", "-q", "-m", "first")
    tree.git("sparse-checkout", "set", "--no-cone", "/*", "!/hidden.py")
    assert not (tree.root / "hidden.py").exists()
    return tree


@needs_ruff
def test_a_file_that_a_sparse_checkout_hides_does_not_count_as_fixed(sparse_tree):
    result = sparse_tree.run()

    assert result.returncode == 0, result.stdout + result.stderr


@needs_ruff
def test_pruning_keeps_the_findings_of_a_file_that_a_sparse_checkout_hides(sparse_tree):
    sparse_tree.write_module("x = 1\n")

    result = sparse_tree.run("--prune")

    assert result.returncode == 0, result.stdout + result.stderr
    assert sparse_tree.baseline() == {"hidden.py": [SYS_UNUSED]}


@needs_ruff
def test_rewriting_keeps_the_findings_of_a_file_that_a_sparse_checkout_hides(sparse_tree):
    sparse_tree.write_module("import json\n")

    result = sparse_tree.run("--rewrite")

    assert result.returncode == 0, result.stdout + result.stderr
    assert sparse_tree.baseline() == {"hidden.py": [SYS_UNUSED], "mod.py": [JSON_UNUSED]}


@needs_ruff
def test_moving_to_a_file_that_a_sparse_checkout_hides_says_so(sparse_tree):
    # git tracks hidden.py, so "git add" would be the wrong advice.
    (sparse_tree.root / "mod.py").unlink()

    result = sparse_tree.run("--move", "mod.py", "hidden.py")

    assert result.returncode == 1
    assert "sparse checkout leaves hidden.py out" in result.stdout
    assert "git add" not in result.stdout
    assert sparse_tree.baseline() == {"hidden.py": [SYS_UNUSED], "mod.py": [OS_UNUSED]}


@needs_ruff
def test_outside_a_git_repository_the_tool_says_that_it_checks_every_file(tree):
    result = tree.run()

    assert "every file" in result.stderr


@needs_ruff
def test_a_file_name_outside_ascii_is_matched_whatever_the_locale(tree):
    name = "\u9855\u5fae\u93e1.py"
    (tree.root / name).write_text("import os\n", encoding="utf-8")
    (tree.root / "ruff_baseline.json").write_text(json.dumps({name: [OS_UNUSED]}), encoding="utf-8")
    tree.git("init", "-q")
    tree.git("add", ".")
    ascii_locale = {**os.environ, "LC_ALL": "C", "LANG": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"}

    result = tree.run(env=ascii_locale)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "mod.py:1:8: F401 `os` imported but unused" in result.stdout
    assert "Fixed findings" not in result.stdout


@needs_ruff
def test_our_own_rules_read_a_file_with_a_name_outside_ascii_whatever_the_locale(tree):
    # On Linux an ASCII locale makes Python encode file names as ASCII, and opening this name by its text
    # fails. (macOS always uses UTF-8, so only Linux shows it.)
    name = "\u9855\u5fae\u93e1.py"
    (tree.root / name).write_text("ready = hasattr(object, 'home')\n", encoding="utf-8")
    (tree.root / "ruff_baseline.json").write_text(
        json.dumps({name: [HASATTR], "mod.py": [OS_UNUSED]}), encoding="utf-8"
    )
    tree.git("init", "-q")
    tree.git("add", ".")
    ascii_locale = {**os.environ, "LC_ALL": "C", "LANG": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"}

    result = tree.run(env=ascii_locale)

    assert result.returncode == 0, result.stdout + result.stderr


@needs_ruff
@pytest.mark.parametrize(
    "cwd, tool_path", [(REPO, "software/tools/ruff_baseline.py"), (SOFTWARE, "tools/ruff_baseline.py")]
)
def test_the_prune_hint_is_the_command_for_this_folder_and_this_root(tmp_path, cwd, tool_path):
    tree = Tree(tmp_path / "a tree")  # a space: the hint has to quote it
    tree.write_baseline({"mod.py": [OS_UNUSED]})
    tree.write_module("x = 1\n")

    result = tree.run(cwd=cwd)

    hint = f"python {tool_path.replace('/', os.sep)} --root {shlex.quote(str(tree.root))} --prune"
    assert hint in result.stdout


def test_the_prune_hint_names_no_root_for_the_repository_itself(tool):
    assert "--root" not in tool.this_tool(tool.SOFTWARE)


@needs_ruff
def test_a_broken_config_in_an_untracked_folder_does_not_stop_the_check(tree):
    tree.write_baseline({"mod.py": [OS_UNUSED]})
    (tree.root / "scratch").mkdir()
    (tree.root / "scratch" / "pyproject.toml").write_text("this is [not toml\n", encoding="utf-8")

    result = tree.run()

    assert result.returncode == 0, result.stdout + result.stderr


@needs_ruff
def test_a_config_in_a_subfolder_does_not_change_the_rules_there(tree):
    tree.write_module("x = 1\n")
    (tree.root / "sub").mkdir()
    (tree.root / "sub" / "ruff.toml").write_text('[lint]\nselect = ["E"]\n', encoding="utf-8")
    (tree.root / "sub" / "inner.py").write_text("import os\n", encoding="utf-8")

    result = tree.run()

    assert result.returncode == 1
    assert "sub/inner.py:1:8: F401 `os` imported but unused" in result.stdout


@needs_ruff
def test_a_vendor_file_named_on_the_command_line_is_still_skipped():
    # black skips these through extend-exclude; ruff has to skip them too when a path names them directly.
    vendor = [
        name
        for name in ("control/toupcam.py", "control/dcam.py", "control/gxipy/gxiapi.py")
        if (SOFTWARE / name).exists()
    ]
    assert vendor

    result = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--no-cache", "--output-format", "concise", *vendor],
        cwd=SOFTWARE,
        capture_output=True,
        encoding="utf-8",
    )

    assert result.returncode == 0, result.stdout
