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
same pull request changes the ruff rules in pyproject.toml or the pinned ruff version. The rules are what the
[tool.ruff] table and the tables under it say; a comment, the layout or the order of a list does not count.

Besides ruff's rules there are rules of our own (OWN_RULES), for habits ruff has no rule for. Their findings
go through the same baseline. They leave tests/ out, and a deliberate case takes a comment
`# noqa: <rule> <reason>` on the line where it starts; without the reason the finding stays.

Only files git tracks count (a staged new file is tracked), so a scratch file never fails a commit. A file
that a sparse checkout leaves out cannot be checked, so its baseline findings stay as they are.
"""

import argparse
import ast
import io
import itertools
import json
import os
import re
import shlex
import subprocess
import sys
import tokenize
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


def _by_meaning(value):
    """A TOML value in a form that compares by what it means to ruff: a list of strings (rule codes, file
    patterns) is a set of them, in any order."""
    if isinstance(value, dict):
        return {key: _by_meaning(item) for key, item in value.items()}
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return sorted(set(value))
    if isinstance(value, list):
        return [_by_meaning(item) for item in value]
    return value


def ruff_settings(pyproject: Optional[str], where: str) -> dict:
    """The [tool.ruff] table of a pyproject.toml, with every table under it, as _by_meaning gives it. Comments,
    layout and other tables do not count. No file (None) and a file without that table have no settings: {}.

    `where` names the file in the message when it is not TOML.
    """
    if pyproject is None:
        return {}
    # Only --added-since reads TOML, so the check that every commit runs needs neither parser.
    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10
        try:
            import tomli as tomllib
        except ModuleNotFoundError:
            # Going on without the rules would let added entries pass.
            raise SystemExit(
                "Comparing the ruff rules needs a TOML parser: tomllib (Python 3.11 or newer) or tomli\n"
                "(pip install tomli)."
            )
    try:
        parsed = tomllib.loads(pyproject)
    except tomllib.TOMLDecodeError as error:
        raise SystemExit(f"{where} is not valid TOML ({error}), so its ruff rules cannot be compared.")
    return _by_meaning(parsed.get("tool", {}).get("ruff", {}))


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
    # A call written `hasattr(...)`; an alias of hasattr is not followed.
    "SQ001": (
        "`hasattr` guard: make the attribute always exist, or mark a real boundary with `# noqa: SQ001` "
        "and the reason"
    ),
}
# A mark without its reason does not hide a finding; the finding then says what is missing.
WITHOUT_REASON = "{message}. The `# noqa: {code}` on this line needs a reason after the code"
# A test may ask what an object has.
OWN_RULES_LEAVE_OUT = ("tests/",)

# `noqa` in any case, the codes in upper case, as ruff reads them.
_NOQA = re.compile(r"#\s*(?i:noqa)\s*:([^#]*)")
_CODE = re.compile(r"[A-Z]+[0-9]+")


def _mark(comment: str) -> Tuple[Set[str], bool]:
    """The codes of a `# noqa: <codes> <reason>` comment, and whether a reason follows them.

    The codes are the words right after the colon that have the shape of a code; a code further on is part
    of the reason.
    """
    mark = _NOQA.search(comment)
    words = mark.group(1).replace(",", " ").split() if mark else []
    codes = list(itertools.takewhile(_CODE.fullmatch, words))
    return set(codes), len(words) > len(codes)


def _lines(source: bytes) -> List[str]:
    """The lines of a file as text, in the encoding its coding line or BOM gives (else UTF-8), split where
    Python splits them (not at a form feed, as str.splitlines would)."""
    encoding, _ = tokenize.detect_encoding(io.BytesIO(source).readline)
    return io.StringIO(source.decode(encoding), newline="").readlines()


def _comments(source: bytes) -> Dict[int, str]:
    """The comment of each line, by row. Only a real comment is a mark, not the same text inside a string."""
    tokens = tokenize.tokenize(io.BytesIO(source).readline)
    return {token.start[0]: token.string for token in tokens if token.type == tokenize.COMMENT}


def _column(line: str, offset: int) -> int:
    """ruff's column of a place in a line: in characters, from 1. ast gives the offset in UTF-8 bytes."""
    return len(line.encode("utf-8")[:offset].decode("utf-8")) + 1


def own_findings(source: bytes, filename: str) -> List[dict]:
    """What our own rules find in one file, given as its bytes: ast and tokenize honour its coding line."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        # A syntax error, bytes that the file's encoding cannot decode (both SyntaxError) or a null byte
        # (ValueError before Python 3.12). ruff reports the file as invalid-syntax, and that finding is compared
        # with the baseline. Only a file that is not UTF-8 ruff skips, with a warning that this tool does not show.
        return []
    places = sorted(
        (node.lineno, node.col_offset)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "hasattr"
    )
    if not places:
        return []
    lines = _lines(source)
    # Tokenizing is slow (pure Python before 3.12), so only a file whose call shares its line with the text
    # of a mark is tokenized. A line without that text has no mark in its comment.
    comments = _comments(source) if any(_NOQA.search(lines[row - 1]) for row, _ in places) else {}
    found = []
    for row, offset in places:
        codes, reason = _mark(comments.get(row, ""))
        if "SQ001" not in codes:
            message = OWN_RULES["SQ001"]
        elif not reason:
            message = WITHOUT_REASON.format(message=OWN_RULES["SQ001"], code="SQ001")
        else:
            continue
        location = {"row": row, "column": _column(lines[row - 1], offset)}
        found.append({"filename": filename, "code": "SQ001", "message": message, "location": location})
    return found


def run_own_rules(root: Path, counted: Optional[Set[str]]) -> List[dict]:
    """Our own rules on the Python files ruff checks, so that both skip the same vendor code.

    `counted` holds the files that count, named as git_files() names them; None when every file counts. A
    file that does not count is not even opened: it may be a scratch file nobody can read.
    """
    found: List[dict] = []
    for name in _ruff_check(root, "--show-files").splitlines():
        path = Path(name)
        relative = path.relative_to(root).as_posix()
        if path.suffix != ".py" or relative.startswith(OWN_RULES_LEAVE_OUT):
            continue
        if counted is not None and relative not in counted:
            continue
        # Opened by the bytes of its name: ruff printed the name in UTF-8, and with an ASCII locale Python
        # on Linux cannot encode a name outside ASCII to open it.
        with open(name.encode("utf-8"), "rb") as file:
            found.extend(own_findings(file.read(), name))
    return found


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
    """A file as it is at a git revision; None when that revision does not have it. Any other failure of
    git stops the tool: taken for "not there", it would pass a baseline that was never compared.

    `path` starts with "./" when it is counted from `root`; otherwise from the top of the repository.
    """
    # ls-tree counts a path from the current folder (root); --full-tree makes it count from the top, as
    # `git show REV:path` does for a path without "./".
    from_top = [] if path.startswith("./") else ["--full-tree"]
    listed = _git(root, "ls-tree", "--name-only", *from_top, revision, "--", path)
    if listed.returncode != 0:
        raise SystemExit(f"git could not list {path} at {revision}:\n{listed.stderr.strip()}")
    if not listed.stdout.strip():
        return None
    shown = _git(root, "show", f"{revision}:{path}")
    if shown.returncode != 0:
        raise SystemExit(f"git could not read {path} at {revision}:\n{shown.stderr.strip()}")
    return shown.stdout


def rules_changed_since(root: Path, revision: str) -> Optional[str]:
    """How the rules differ from those at a git revision, which is when a baseline may hold more entries;
    None when they are the same."""
    pyproject = root / "pyproject.toml"
    before = ruff_settings(at_revision(root, revision, "./pyproject.toml"), f"pyproject.toml at {revision}")
    if before != ruff_settings(pyproject.read_text(encoding="utf-8"), str(pyproject)):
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
    tracked = git_files(root)
    now = findings(run_ruff(root) + run_own_rules(root, tracked.present if tracked is not None else None), root)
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
