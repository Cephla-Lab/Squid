"""A short run of tools/soak_mosaic_view.py: frames streamed into the mosaic view from a thread while its GUI is
driven at random. The tool runs the view in a process of its own and watches it from outside, so a hang or a
crash of the graphics driver fails this test instead of ending the test run."""

import json
import os
import subprocess
import sys

import pytest

SOFTWARE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.mark.parametrize("seed", [1, 2])
def test_the_mosaic_view_survives_an_acquisition_and_a_restless_user(seed):
    run = subprocess.run(
        [sys.executable, os.path.join("tools", "soak_mosaic_view.py"), "--seconds", "8", "--seed", str(seed)],
        cwd=SOFTWARE_DIR,
        env=dict(os.environ, PYTHONFAULTHANDLER="1"),  # a crash says where
        capture_output=True,
        text=True,
        timeout=240,
    )
    lines = run.stdout.strip().splitlines()
    assert lines, run.stderr[-2000:]
    summary = json.loads(lines[-1])
    if summary["result"] == "skipped":
        pytest.skip(summary.get("reason", "no OpenGL here"))
    assert summary["result"] == "ok" and run.returncode == 0, "\n".join(summary["problems"]) + run.stdout[-14000:]
    assert summary["frames"] > 100 and summary["actions"] > 20, summary
