"""Hold ruff's findings to ruff_baseline.json: nothing new may appear, and what is fixed leaves the file.

    python tools/ruff_baseline.py                 check (what CI and pre-commit run)
    python tools/ruff_baseline.py --prune         drop fixed findings from the baseline
    python tools/ruff_baseline.py --move OLD NEW  code moved from file OLD to file NEW: its findings go with it
    python tools/ruff_baseline.py --rewrite       record today's findings; only for a change of ruff version
    python tools/ruff_baseline.py --added-since REVISION
                                                  fail when the baseline lists entries it did not list at that
                                                  git revision (CI runs it on a pull request, against its base)

The rules are in pyproject.toml ([tool.ruff]). The baseline lists the findings the code already had when
this check started, per file and without line numbers. Old code may stay as it is, and no file gains a new
finding - not even a file that has old ones. The baseline only shrinks: fix a finding, prune, commit.

Code that moves to another file (a renamed file, a class into a module of its own) takes its findings along
with --move. It moves a finding only when OLD lost it and NEW has it, so it cannot add one. --rewrite accepts
whatever ruff finds today; it is not the command for a rename.

--rewrite and an edit by hand can add entries, and the check alone would then pass. So on a pull request CI
also compares the baseline with the one on the base branch (--added-since): an added entry fails, unless the
same pull request changes the ruff rules in pyproject.toml or the pinned ruff version.

Besides ruff's rules there are rules of our own (OWN_RULES), for habits ruff has no rule for. Their findings
go through the same baseline. They leave tests/ out, and a deliberate case takes `# noqa: <rule>` on its line,
with the reason.

Only files git tracks count (a staged new file is tracked), so a scratch file never fails a commit. A file
that a sparse checkout leaves out cannot be checked, so its baseline findings stay as they are.
"""

import argparse
import ast
import functools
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


def same_finding(one: str, other: str) -> bool:
    """Whether two baseline entries are one finding, worded by ruff for two kinds of file.

    In some files ruff adds advice after a semicolon. In an __init__.py, an unused import of one of the
    project's own modules reads "... imported but unused; consider removing, adding to `__all__`, or using a
    redundant alias".
    """
    shorter, longer = sorted((one, other), key=len)
    return longer == shorter or longer.startswith(shorter + ";")


def _beyond_the_baseline(new: List[New]) -> Dict[str, List[str]]:
    """File -> the findings it has beyond the baseline, each as often as it is beyond."""
    result: Dict[str, List[str]] = {}
    for item in new:
        result.setdefault(item.file, []).extend([item.key] * item.extra)
    return result


def _pairs(left: List[str], arrived: List[str]) -> List[Tuple[str, str]]:
    """Each finding of `arrived` with the finding of `left` it is; a finding of `left` is used once."""
    waiting = Counter(left)
    pairs, reworded = [], []
    # The same words first, for every finding: a reworded pair must not use up an entry that another
    # finding matches word for word.
    for key in sorted(arrived):
        if waiting[key] > 0:
            waiting[key] -= 1
            pairs.append((key, key))
        else:
            reworded.append(key)
    for key in reworded:
        match = next((old for old in sorted(waiting) if waiting[old] > 0 and same_finding(old, key)), None)
        if match is not None:
            waiting[match] -= 1
            pairs.append((match, key))
    return sorted(pairs, key=lambda pair: pair[1])


def moved(baseline: Baseline, now: List[Finding], old: str, new: str) -> Tuple[Baseline, List[Tuple[str, str]]]:
    """The baseline after the findings that left `old` and are now in `new` went there, and those findings
    as (worded in old, worded in new).

    A finding `new` has that `old` did not give up stays out of the baseline: it is a new finding.
    """
    beyond, gone = compare(baseline, now)
    pairs = _pairs(gone.get(old, []), _beyond_the_baseline(beyond).get(new, []))
    result = {file: list(keys) for file, keys in baseline.items()}
    for was, is_now in pairs:
        result[old].remove(was)
        result.setdefault(new, []).append(is_now)
    return {file: sorted(keys) for file, keys in result.items() if keys}, pairs


def likely_moves(new: List[New], fixed: Baseline) -> List[Tuple[str, str, int]]:
    """(old file, new file, how many): findings that left one file while the same ones entered another."""
    moves = []
    for old, gone in fixed.items():
        for file, arrived in _beyond_the_baseline(new).items():
            count = len(_pairs(gone, arrived))
            if count and file != old:
                moves.append((old, file, count))
    return moves


def _count(number: int) -> str:
    return f"{number} finding" if number == 1 else f"{number} findings"


def move_report(moves: List[Tuple[str, str]], old: str, new: str) -> str:
    lines = [f"Moved {_count(len(moves))} from {old} to {new}."]
    reworded = [(was, is_now) for was, is_now in moves if was != is_now]
    if reworded:
        lines.append(f"ruff words {len(reworded)} of them differently there:")
        for was, is_now in reworded:
            lines.extend([f"  {was}", f"    -> {is_now}"])
    return "\n".join(lines)


def gained(base: Baseline, current: Baseline) -> Baseline:
    """The entries of `current` that `base` does not list, by file.

    An entry that only changed file is not gained, also when ruff words it differently in its new file.
    """
    extra = {file: list((Counter(keys) - Counter(base.get(file, []))).elements()) for file, keys in current.items()}
    spare = [key for file, keys in base.items() for key in (Counter(keys) - Counter(current.get(file, []))).elements()]
    from_another_file = Counter(new for _, new in _pairs(spare, [key for keys in extra.values() for key in keys]))
    result: Baseline = {}
    for file in sorted(extra):
        for key in sorted(extra[file]):
            if from_another_file[key] > 0:
                from_another_file[key] -= 1
            else:
                result.setdefault(file, []).append(key)
    return result


def ruff_tables(pyproject: str) -> List[str]:
    """The lines of the [tool.ruff...] tables of a pyproject.toml, without comments and blank lines."""
    lines, inside = [], False
    for line in pyproject.splitlines():
        line = line.strip()
        if line.startswith("["):
            inside = line.startswith("[tool.ruff")
        if inside and line and not line.startswith("#"):
            lines.append(line)
    return lines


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
    for old, file, count in likely_moves(new, fixed):
        lines.append(f"{_count(count)} left {old}, and the same {count} entered {file}.")
        lines.append("If that code moved there, do not fix or prune: move its findings with it, then check again:")
        lines.append(f"  {tool} --move {shlex.quote(old)} {shlex.quote(file)}")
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


def _ruff_check(root: Path, *options: str) -> str:
    """What `ruff check` prints for the whole of `root`, with the given options."""
    # --config: the root's pyproject.toml alone decides the rules. Left to look for itself, ruff also reads
    # every config file in the folders below: one in a subfolder changes the rules there, and a broken one
    # in a scratch folder stops the run. With --config, the paths in that file are taken from the current
    # folder, hence cwd=root.
    # --no-respect-gitignore: ruff would skip a tracked file that a .gitignore pattern matches. Which files
    # count is decided from git's own list (git_files), not from ignore patterns.
    command = [sys.executable, "-m", "ruff", "check", ".", "--config", str(root / "pyproject.toml")]
    check = subprocess.run(
        [*command, "--no-cache", "--no-respect-gitignore", *options], cwd=root, capture_output=True, encoding="utf-8"
    )
    if check.returncode != 0:
        raise SystemExit(f"ruff did not run:\n{check.stderr}")
    return check.stdout


def run_ruff(root: Path) -> List[dict]:
    version = subprocess.run([sys.executable, "-m", "ruff", "--version"], capture_output=True, encoding="utf-8")
    problem = version_problem(version.stdout)
    if problem:
        raise SystemExit(problem)
    return json.loads(_ruff_check(root, "--output-format", "json", "--exit-zero"))


# --- Rules of our own ------------------------------------------------------------------------------------
# For habits ruff has no rule for. A finding has the shape of an item of ruff's JSON output, so it goes
# through the same baseline. Each code is also listed in pyproject.toml ([tool.ruff.lint] external).

OWN_RULES = {
    "SQ001": (
        "`hasattr` guard: make the attribute always exist, or mark a real boundary with `# noqa: SQ001` "
        "and the reason"
    ),
    # A setting of control/_def.py that another module assigns while the program runs (Preferences, the
    # control server). `from control._def import NAME`, or `import *` and the bare name, binds the value of
    # that moment: the reader never sees a later change.
    "SQ002": (
        "`{name}` is a copy of control._def.{name}, which the program changes while it runs: "
        "read `control._def.{name}`"
    ),
}
# A test may ask what an object has.
OWN_RULES_LEAVE_OUT = ("tests/",)

_NOQA = re.compile(r"#\s*noqa\s*:([^#]*)", re.IGNORECASE)


def _marked(line: str, code: str) -> bool:
    """Whether the line carries `# noqa: <code>` (other codes may be beside it)."""
    mark = _NOQA.search(line)
    return mark is not None and code in re.findall(r"[A-Z]+[0-9]+", mark.group(1))


@functools.lru_cache(maxsize=None)
def _parsed(source: str) -> Optional[ast.AST]:
    try:
        return ast.parse(source)
    except (SyntaxError, ValueError):
        return None  # ruff reports a file that does not parse


def _names_of_the_def_module(tree: ast.AST) -> Tuple[bool, Set[str]]:
    """How a module refers to the control._def module: whether as `control._def`, and under which other
    names (`import control._def as settings`, `from control import _def`)."""
    dotted, others = False, set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "control._def" and alias.asname:
                    others.add(alias.asname)
                elif alias.name == "control._def":
                    dotted = True
        elif isinstance(node, ast.ImportFrom) and node.module == "control":
            others.update(alias.asname or alias.name for alias in node.names if alias.name == "_def")
    return dotted, others


def _is_the_def_module_here(node: ast.AST, dotted: bool, others: Set[str]) -> bool:
    if isinstance(node, ast.Name):
        return node.id in others
    return (
        dotted
        and isinstance(node, ast.Attribute)
        and node.attr == "_def"
        and isinstance(node.value, ast.Name)
        and node.value.id == "control"
    )


def runtime_settings(sources: Dict[str, str]) -> Set[str]:
    """The names of control/_def.py that a module assigns while the program runs, as `control._def.NAME = ...`.

    `sources` is file name -> source text. control/_def.py sets its own names as plain names, which do not
    count. A name given to setattr() by a variable cannot be known.
    """
    names: Set[str] = set()
    for source in sources.values():
        tree = _parsed(source)
        if tree is None:
            continue
        dotted, others = _names_of_the_def_module(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
                if _is_the_def_module_here(node.value, dotted, others):
                    names.add(node.attr)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "setattr":
                if len(node.args) == 3 and _is_the_def_module_here(node.args[0], dotted, others):
                    if isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
                        names.add(node.args[1].value)
    return names


def _stale_settings(tree: ast.AST, settings: Set[str]) -> List[Tuple[int, int, str]]:
    """(row, column, name) of each copy of a runtime setting: where it is imported by name, and where its
    bare name is read after `from control._def import *`."""
    places, star = [], False
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "control._def" and node.level == 0:
            star = star or any(alias.name == "*" for alias in node.names)
            places.extend(
                (node.lineno, node.col_offset + 1, alias.name) for alias in node.names if alias.name in settings
            )
    if star:
        # A name this module binds itself is its own, not the copy from the star import.
        own = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load)}
        own |= {node.arg for node in ast.walk(tree) if isinstance(node, ast.arg)}
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in settings - own:
                places.append((node.lineno, node.col_offset + 1, node.id))
    return places


def own_findings(source: str, filename: str, settings: Set[str] = frozenset()) -> List[dict]:
    """What our own rules find in one file. `settings` is runtime_settings() of the whole program."""
    tree = _parsed(source)
    if tree is None:
        return []
    lines = source.splitlines()
    places = [
        (node.lineno, node.col_offset + 1, "SQ001", OWN_RULES["SQ001"])
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "hasattr"
    ]
    places += [
        (row, column, "SQ002", OWN_RULES["SQ002"].format(name=name))
        for row, column, name in _stale_settings(tree, set(settings))
    ]
    return [
        {"filename": filename, "code": code, "message": message, "location": {"row": row, "column": column}}
        for row, column, code, message in sorted(places)
        if not _marked(lines[row - 1], code)
    ]


def run_own_rules(root: Path) -> List[dict]:
    """Our own rules on the Python files ruff checks, so that both skip the same vendor code."""
    sources: Dict[str, str] = {}
    for name in _ruff_check(root, "--show-files").splitlines():
        path = Path(name)
        if path.suffix != ".py" or path.relative_to(root).as_posix().startswith(OWN_RULES_LEAVE_OUT):
            continue
        # Opened by the bytes of its name: ruff printed the name in UTF-8, and with an ASCII locale Python
        # on Linux cannot encode a name outside ASCII to open it.
        with open(name.encode("utf-8"), "rb") as file:
            sources[name] = file.read().decode("utf-8", errors="replace")
    settings = runtime_settings(sources)
    return [finding for name, source in sources.items() for finding in own_findings(source, name, settings)]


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


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=root, env=git_environment(root), capture_output=True, encoding="utf-8")


def at_revision(root: Path, revision: str, path: str) -> Optional[str]:
    """A file as it is at a git revision; None when that revision does not have it.

    `path` starts with "./" when it is counted from `root`; otherwise from the top of the repository.
    """
    shown = _git(root, "show", f"{revision}:{path}")
    return shown.stdout if shown.returncode == 0 else None


def rules_changed_since(root: Path, revision: str) -> Optional[str]:
    """How the rules differ from those at a git revision, which is when a baseline may hold more entries;
    None when they are the same."""
    before = at_revision(root, revision, "./pyproject.toml")
    now = (root / "pyproject.toml").read_text(encoding="utf-8")
    if before is not None and ruff_tables(before) != ruff_tables(now):
        return "the ruff rules in pyproject.toml changed"
    top = _git(root, "rev-parse", "--show-toplevel").stdout.strip()
    try:
        this_file = Path(__file__).resolve().relative_to(Path(top).resolve()).as_posix()
    except ValueError:  # this tool is not in the repository it checks: its pin was not part of that revision
        return None
    pinned = re.search(r'^RUFF_VERSION = "([^"]+)"', at_revision(root, revision, this_file) or "", re.M)
    if pinned and pinned.group(1) != RUFF_VERSION:
        return f"the pinned ruff changed from {pinned.group(1)} to {RUFF_VERSION}"
    return None


def added_since(root: Path, revision: str) -> int:
    """Check that the baseline lists nothing it did not list at a git revision. The exit code."""
    if _git(root, "rev-parse", "--verify", "--quiet", f"{revision}^{{commit}}").returncode != 0:
        # Not "nothing added": a checkout that fetched one commit has no HEAD^1 to compare with.
        print(f"git does not know the revision {revision} in {root}, so there is nothing to compare with.")
        return 1
    before = at_revision(root, revision, f"./{BASELINE_NAME}")
    if before is None:
        print(f"{BASELINE_NAME} is not in {revision}: nothing to compare with.")
        return 0
    more = gained(json.loads(before), json.loads((root / BASELINE_NAME).read_text(encoding="utf-8")))
    count = sum(len(keys) for keys in more.values())
    if not count:
        print(f"{BASELINE_NAME} lists nothing that it did not list at {revision}.")
        return 0
    entries = "1 entry" if count == 1 else f"{count} entries"
    allowed = rules_changed_since(root, revision)
    if allowed:
        print(f"{BASELINE_NAME} lists {entries} that it did not list at {revision}.")
        print(f"Allowed, because {allowed} since then. Review the diff of {BASELINE_NAME}.")
        return 0
    print(f"{BASELINE_NAME} lists {entries} that it did not list at {revision}:")
    print("\n".join(f"  {file}: {key}" for file, keys in more.items() for key in keys))
    print("The baseline is for findings from before this check, and it only shrinks. Fix these in the code")
    print(f"and take them out of {BASELINE_NAME}. (--rewrite adds whatever ruff finds; it is for a change of")
    print("the ruff version or of the rules, and such a change in the same pull request allows new entries.)")
    return 1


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
        "--move",
        nargs=2,
        metavar=("OLD", "NEW"),
        help=f"code moved from file OLD to file NEW: its findings go with it (files named as in {BASELINE_NAME})",
    )
    mode.add_argument(
        "--rewrite", action="store_true", help="record today's findings; only for a change of ruff version"
    )
    mode.add_argument(
        "--added-since",
        metavar="REVISION",
        help="fail when the baseline lists entries it did not list at this git revision; runs no ruff",
    )
    args = parser.parse_args(argv)
    if args.move and args.move[0] == args.move[1]:
        parser.error("--move needs two different files")

    root = args.root.resolve()
    if args.added_since:
        return added_since(root, args.added_since)
    baseline_file = root / BASELINE_NAME
    now = findings(run_ruff(root) + run_own_rules(root), root)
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

    if args.move:
        old, new_file = args.move
        baseline, moves = moved(baseline, now, old, new_file)
        if not moves:
            # Stop here. The usual report would say to prune the old file's findings, and that loses them.
            print(f"Nothing to move: no finding left {old} and entered {new_file}.")
            print(f"Name both files as {BASELINE_NAME} does: from {root}, with forward slashes.")
            left_out = [name for name in (old, new_file) if name in hidden]
            if left_out:
                print(f"The sparse checkout leaves {' and '.join(left_out)} out, so the move cannot be checked here.")
                print("Run it in a checkout that has both files.")
            elif tracked is not None and new_file not in tracked.present:
                print(f"git does not track {new_file}, and only tracked files are checked. Stage a new file first:")
                print(f"  git add {shlex.quote(new_file)}")
            return 1
        baseline_file.write_text(format_baseline({**baseline, **unchecked}), encoding="utf-8")
        print(move_report(moves, old, new_file))

    new, fixed = compare(baseline, now)
    if new or fixed:
        print(report(new, fixed, this_tool(root)))
    if fails(new, fixed):
        return 1
    print(f"ruff: nothing new ({len(now)} findings, all in {BASELINE_NAME}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
