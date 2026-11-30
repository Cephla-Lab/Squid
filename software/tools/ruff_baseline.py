"""Hold ruff's findings to ruff_baseline.json: nothing new may appear, and what is fixed leaves the file.

    python tools/ruff_baseline.py            check (what CI and pre-commit run)
    python tools/ruff_baseline.py --prune    drop fixed findings from the baseline
    python tools/ruff_baseline.py --rewrite  record today's findings; only for a change of ruff version

The rules are in pyproject.toml ([tool.ruff]). The baseline lists the findings the code already had when
this check started, per file and without line numbers. Old code may stay as it is, and no file gains a new
finding - not even a file that has old ones. The baseline only shrinks: fix a finding, prune, commit.

Only files git tracks count (a staged new file is tracked), so a scratch file never fails a commit. A file
that a sparse checkout leaves out cannot be checked, so its baseline findings stay as they are.
"""

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Set, Tuple

# Other ruff versions word and count findings differently. CI and pre-commit install this one
# (tests/test_ruff_baseline.py checks that they do).
RUFF_VERSION = "0.15.20"

SOFTWARE = Path(__file__).resolve().parents[1]
BASELINE_NAME = "ruff_baseline.json"

# File (relative to the root, forward slashes) -> its findings, each "<rule> <message>". A finding the file
# has twice is listed twice.
Baseline = Dict[str, List[str]]


class Finding(NamedTuple):
    file: str
    key: str  # "<rule> <message>", line numbers replaced so that moving code does not change it
    where: str  # "row:column"
    text: str  # "<rule> <message>" as ruff worded it


class New(NamedTuple):
    file: str
    key: str
    extra: int  # how many more than the baseline has
    found: List[Finding]  # every such finding the file has now; `extra` of them are new


class GitFiles(NamedTuple):
    present: Set[str]  # tracked, and in the working tree
    hidden: Set[str]  # tracked, and left out of the working tree by a sparse checkout


_LINE_NUMBER = re.compile(r"\bline \d+\b")


def findings(ruff_json: List[dict], root: Path) -> List[Finding]:
    """The findings in `ruff check --output-format json` output, in ruff's order."""
    return [
        Finding(
            file=Path(item["filename"]).relative_to(root).as_posix(),
            key=f'{item["code"]} {_LINE_NUMBER.sub("line N", item["message"])}',
            where=f'{item["location"]["row"]}:{item["location"]["column"]}',
            text=f'{item["code"]} {item["message"]}',
        )
        for item in ruff_json
    ]


def as_baseline(now: List[Finding]) -> Baseline:
    baseline: Baseline = {}
    for finding in now:
        baseline.setdefault(finding.file, []).append(finding.key)
    return baseline


def compare(baseline: Baseline, now: List[Finding]) -> Tuple[List[New], Baseline]:
    """What `now` has beyond the baseline, and what the baseline lists that is gone."""
    allowed = Counter((file, key) for file, keys in baseline.items() for key in keys)
    found = Counter((finding.file, finding.key) for finding in now)

    new = [
        New(file, key, count - allowed[file, key], [f for f in now if (f.file, f.key) == (file, key)])
        for (file, key), count in sorted(found.items())
        if count > allowed[file, key]
    ]
    fixed: Baseline = {}
    for (file, key), count in sorted(allowed.items()):
        gone = count - found[file, key]
        if gone > 0:
            fixed.setdefault(file, []).extend([key] * gone)
    return new, fixed


def pruned(baseline: Baseline, now: List[Finding]) -> Baseline:
    """The baseline without its fixed findings. New findings are not added."""
    _, fixed = compare(baseline, now)
    result: Baseline = {}
    for file, keys in baseline.items():
        left = Counter(keys) - Counter(fixed.get(file, []))
        if left:
            result[file] = sorted(left.elements())
    return result


def format_baseline(baseline: Baseline) -> str:
    """One finding per line, sorted, so that two branches that each fix something merge cleanly."""
    ordered = {file: sorted(keys) for file, keys in sorted(baseline.items()) if keys}
    return json.dumps(ordered, indent=1, ensure_ascii=False) + "\n"


def fails(new: List[New], fixed: Baseline) -> bool:
    """Whether the check fails.

    A new finding always fails. A fixed finding still listed in the baseline fails too: left there, it
    would let the same finding come back unnoticed.
    """
    return bool(new or fixed)


def report(new: List[New], fixed: Baseline, tool: str) -> str:
    """What to tell the developer. `tool` is the command that runs this file from where they are (this_tool)."""
    lines = []
    if new:
        lines.append(f"New ruff findings (not in {BASELINE_NAME}):")
        for item in new:
            lines.extend(f"  {finding.file}:{finding.where}: {finding.text}" for finding in item.found)
            if item.extra < len(item.found):
                known = len(item.found) - item.extra
                lines.append(f"    ({known} of these {len(item.found)} are in the baseline; {item.extra} new)")
        lines.append("Fix them in the code. The baseline is for findings from before this check, not for new ones.")
    if fixed:
        lines.append(f"Fixed findings that {BASELINE_NAME} still lists:")
        lines.extend(f"  {file}: {key}" for file, keys in fixed.items() for key in keys)
        lines.append(f"Drop them with:  {tool} --prune   (then commit {BASELINE_NAME})")
    return "\n".join(lines)


def version_problem(version_output: str) -> Optional[str]:
    """Why `ruff --version` output is not the pinned ruff, or None when it is."""
    words = version_output.split()
    installed = words[-1] if words else "none"
    if installed == RUFF_VERSION:
        return None
    return (
        f"This check needs ruff {RUFF_VERSION} and found ruff {installed}. Another version words and counts\n"
        f"findings differently, so the baseline would not match. Install the pinned one:\n"
        f"  pip install ruff=={RUFF_VERSION}"
    )


def run_ruff(root: Path) -> List[dict]:
    ruff = [sys.executable, "-m", "ruff"]
    version = subprocess.run([*ruff, "--version"], capture_output=True, encoding="utf-8")
    problem = version_problem(version.stdout)
    if problem:
        raise SystemExit(problem)
    # --config: the root's pyproject.toml alone decides the rules. Left to look for itself, ruff also reads
    # every config file in the folders below: one in a subfolder changes the rules there, and a broken one
    # in a scratch folder stops the run. With --config, the paths in that file are taken from the current
    # folder, hence cwd=root.
    # --no-respect-gitignore: ruff would skip a tracked file that a .gitignore pattern matches. Which files
    # count is decided from git's own list (git_files), not from ignore patterns.
    config = ["--config", str(root / "pyproject.toml")]
    check = subprocess.run(
        [
            *ruff,
            "check",
            ".",
            *config,
            "--output-format",
            "json",
            "--exit-zero",
            "--no-cache",
            "--no-respect-gitignore",
        ],
        cwd=root,
        capture_output=True,
        encoding="utf-8",
    )
    if check.returncode != 0:
        raise SystemExit(f"ruff did not run:\n{check.stderr}")
    return json.loads(check.stdout)


def _git_dir(cwd: Optional[Path], env: Optional[Dict[str, str]]) -> Optional[str]:
    try:
        found = subprocess.run(
            ["git", "rev-parse", "--absolute-git-dir"], cwd=cwd, env=env, capture_output=True, encoding="utf-8"
        )
    except OSError:
        return None
    return found.stdout.strip() if found.returncode == 0 else None


def git_environment(root: Path) -> Dict[str, str]:
    """The environment for a git command about `root`, also when this tool runs inside a git hook."""
    # A git hook runs with GIT_DIR and GIT_INDEX_FILE set, and with GIT_DIR git answers for another folder
    # than `root`. Without the GIT_ variables it finds the repository from `root` itself.
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    # The index is the exception. `git commit <path>` and `git commit -a` commit from a temporary index, and
    # that is the one to list: it holds what this commit will contain. It is kept when the hook's
    # repository is the one `root` is in. A relative path is relative to the hook's folder.
    index = os.environ.get("GIT_INDEX_FILE")
    if index:
        hooks_repository = _git_dir(None, None)
        if hooks_repository is not None and hooks_repository == _git_dir(root, env):
            env["GIT_INDEX_FILE"] = os.path.abspath(index)
    return env


def git_files(root: Path) -> Optional[GitFiles]:
    """The files under root that git tracks, staged ones included; None when git cannot list them."""
    env = git_environment(root)
    try:
        listing = subprocess.run(
            ["git", "ls-files", "-z", "-t"], cwd=root, env=env, capture_output=True, encoding="utf-8"
        )
    except OSError as error:
        why = str(error)
    else:
        if listing.returncode == 0:
            # Each entry is "<tag> <path>"; the tag S marks a file a sparse checkout leaves out.
            entries = [entry.split(" ", 1) for entry in listing.stdout.split("\0") if entry]
            return GitFiles(
                present={name for tag, name in entries if tag != "S"},
                hidden={name for tag, name in entries if tag == "S"},
            )
        why = (listing.stderr.strip().splitlines() or [f"git exit code {listing.returncode}"])[0]
    print(f"git did not list the files under {root} ({why}): checking every file ruff finds.", file=sys.stderr)
    return None


def this_tool(root: Path) -> str:
    """The command that runs this file on `root` from the current folder."""
    try:
        command = f"python {os.path.relpath(__file__)}"
    except ValueError:  # Windows: this file is on another drive than the current folder
        command = f"python {Path(__file__).resolve()}"
    return command if root == SOFTWARE else f"{command} --root {shlex.quote(str(root))}"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--root", type=Path, default=SOFTWARE, help=f"folder to check; holds pyproject.toml and {BASELINE_NAME}"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prune", action="store_true", help="drop fixed findings from the baseline")
    mode.add_argument(
        "--rewrite", action="store_true", help="record today's findings; only for a change of ruff version"
    )
    args = parser.parse_args(argv)

    root = args.root.resolve()
    baseline_file = root / BASELINE_NAME
    now = findings(run_ruff(root), root)
    tracked = git_files(root)
    if tracked is not None:
        now = [finding for finding in now if finding.file in tracked.present]
    hidden = tracked.hidden if tracked is not None else set()

    recorded: Baseline = {}
    if baseline_file.exists() or not args.rewrite:
        recorded = json.loads(baseline_file.read_text(encoding="utf-8"))
    # A file the sparse checkout leaves out was not checked: its findings are neither fixed nor new.
    unchecked = {file: keys for file, keys in recorded.items() if file in hidden}
    baseline = {file: keys for file, keys in recorded.items() if file not in hidden}

    if args.rewrite:
        baseline_file.write_text(format_baseline({**as_baseline(now), **unchecked}), encoding="utf-8")
        print(f"{BASELINE_NAME} rewritten from {len(now)} findings. Review its diff: an added line is accepted debt.")
        return 0

    if args.prune:
        baseline = pruned(baseline, now)
        baseline_file.write_text(format_baseline({**baseline, **unchecked}), encoding="utf-8")

    new, fixed = compare(baseline, now)
    if new or fixed:
        print(report(new, fixed, this_tool(root)))
    if fails(new, fixed):
        return 1
    print(f"ruff: nothing new ({len(now)} findings, all in {BASELINE_NAME}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
