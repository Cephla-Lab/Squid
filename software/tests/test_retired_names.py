"""Names that were renamed: no code may use the old one.

A pull request written before a rename still uses the old name, and git merges it without a conflict. This
test then fails on it and says what the new name is.

An old name may stay for a while as a method that only calls the new one, so that such a pull request cannot
break the program when it merges. RETIRED names the one file that may still define it.
"""

import subprocess
from pathlib import Path
from unittest.mock import MagicMock

SOFTWARE = Path(__file__).resolve().parents[1]

# old name -> (new name, the file that may still define the old name as a method, or None)
RETIRED = {
    "request_abort_aquisition": ("request_abort_acquisition", "control/core/multi_point_controller.py"),
}


def _python_files():
    """The Python files git tracks under software/ (every Python file there when git cannot list them)."""
    try:
        listing = subprocess.run(
            ["git", "ls-files", "-z", "--", "*.py"], cwd=SOFTWARE, capture_output=True, encoding="utf-8"
        )
    except OSError:
        listing = None
    if listing is not None and listing.returncode == 0:
        names = [name for name in listing.stdout.split("\0") if name]
    else:
        names = [path.relative_to(SOFTWARE).as_posix() for path in SOFTWARE.rglob("*.py")]
    return [name for name in names if (SOFTWARE / name).is_file()]  # a sparse checkout leaves some out


def test_no_code_uses_a_retired_name():
    this_file = Path(__file__).resolve().relative_to(SOFTWARE).as_posix()
    uses = []
    for name in _python_files():
        if name == this_file:
            continue
        lines = (SOFTWARE / name).read_text(encoding="utf-8", errors="replace").splitlines()
        for number, line in enumerate(lines, 1):
            for old, (new, still_defined_in) in RETIRED.items():
                if old not in line:
                    continue
                if name == still_defined_in and line.strip().startswith(f"def {old}("):
                    continue
                uses.append(f"{name}:{number}: {old} was renamed to {new}")

    assert not uses, "Use the new name:\n" + "\n".join(uses)


def test_the_retired_abort_name_still_asks_for_the_abort():
    from control.core.multi_point_controller import MultiPointController

    controller = MagicMock()

    MultiPointController.request_abort_aquisition(controller)

    controller.request_abort_acquisition.assert_called_once_with()
