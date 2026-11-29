"""tools/ruff_baseline.py: ruff may find nothing beyond ruff_baseline.json, and fixed findings leave that file.

The Lint workflow runs this file with ruff installed. The main test jobs have no ruff, so there the tests that
run the tool for real are skipped and the rest still run.
"""

import importlib.util
import json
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

    assert new == [("control/widgets.py", JSON_UNUSED, 1, ["4:8"])]
    assert fixed == {}


def test_a_finding_that_only_moved_to_other_lines_is_not_new(tool):
    def redefinition(first_row: int, row: int) -> dict:
        message = f"Redefinition of unused `microcontroller` from line {first_row}: `microcontroller` redefined here"
        return _ruff("control/gui_hcs.py", "F811", message, row=row)

    baseline = tool.as_baseline(tool.findings([redefinition(110, 240)], ROOT))
    moved = tool.findings([redefinition(131, 261)], ROOT)

    assert tool.compare(baseline, moved) == ([], {})


def test_one_more_of_a_finding_the_file_already_repeats_is_reported(tool):
    message = "f-string without any placeholders"
    baseline = {"tools/stitcher.py": [f"F541 {message}", f"F541 {message}"]}
    now = tool.findings([_ruff("tools/stitcher.py", "F541", message, row=row, column=11) for row in (3, 8, 12)], ROOT)

    new, fixed = tool.compare(baseline, now)

    assert new == [("tools/stitcher.py", f"F541 {message}", 1, ["3:11", "8:11", "12:11"])]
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

    def run(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(TOOL), "--root", str(self.root), *args], capture_output=True, text=True
        )

    def git(self, *args: str) -> None:
        subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)


@pytest.fixture
def tree(tmp_path):
    return Tree(tmp_path)


@needs_ruff
def test_a_finding_missing_from_the_baseline_fails_and_names_its_line(tree):
    result = tree.run()

    assert result.returncode == 1
    assert "mod.py:1:8: F401 `os` imported but unused" in result.stdout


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
def test_a_finding_in_a_file_git_does_not_track_is_ignored(tree):
    tree.write_module("x = 1\n")
    tree.git("init", "-q")
    tree.git("add", "mod.py", "pyproject.toml", "ruff_baseline.json")
    (tree.root / "scratch.py").write_text("import os\n", encoding="utf-8")

    result = tree.run()

    assert result.returncode == 0, result.stdout + result.stderr


@needs_ruff
def test_a_finding_in_a_newly_staged_file_fails(tree):
    tree.write_module("x = 1\n")
    tree.git("init", "-q")
    (tree.root / "scratch.py").write_text("import os\n", encoding="utf-8")
    tree.git("add", "mod.py", "pyproject.toml", "ruff_baseline.json", "scratch.py")

    result = tree.run()

    assert result.returncode == 1
    assert "scratch.py:1:8: F401 `os` imported but unused" in result.stdout


@needs_ruff
@pytest.mark.parametrize("checkout", ["main", "linked"])
def test_inside_a_commit_hook_the_check_answers_as_it_does_outside(tmp_path, checkout):
    # git gives a hook GIT_DIR and GIT_INDEX_FILE. From a subfolder they make a git command fail (main
    # checkout) or list paths from the top of the repository (linked worktree).
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    no_hooks = tmp_path / "no_hooks"
    no_hooks.mkdir()
    identity = ["-c", "user.name=test", "-c", "user.email=test@example.invalid"]

    def git(cwd: Path, *args: str, hooks_path: Path = no_hooks) -> subprocess.CompletedProcess:
        command = ["git", "-c", f"core.hooksPath={hooks_path}", *identity, *args]
        return subprocess.run(command, cwd=cwd, capture_output=True, text=True)

    repo = tmp_path / "repo"
    repo.mkdir()
    Tree(repo / "software").write_baseline({"mod.py": [OS_UNUSED]})
    for args in (["init", "-q"], ["add", "software"], ["commit", "-q", "-m", "first"]):
        assert git(repo, *args).returncode == 0
    work = repo
    if checkout == "linked":
        work = tmp_path / "linked"
        assert git(repo, "worktree", "add", "-q", str(work)).returncode == 0
    hook = hooks / "pre-commit"
    hook.write_text(
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(TOOL))} --root software\n", encoding="utf-8"
    )
    hook.chmod(0o755)
    (work / "software" / "scratch.py").write_text("import os\n", encoding="utf-8")  # untracked, with a finding
    (work / "software" / "other.py").write_text("y = 2\n", encoding="utf-8")
    assert git(work, "add", "software/other.py").returncode == 0

    commit = git(work, "commit", "-q", "-m", "second", hooks_path=hooks)

    assert commit.returncode == 0, commit.stdout + commit.stderr
