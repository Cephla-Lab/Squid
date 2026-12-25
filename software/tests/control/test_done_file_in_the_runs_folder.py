"""An acquisition's ".done" file is written in the acquisition's own folder.

The file says that a run is over (the readers of a run folder wait for it). The controller wrote it into the folder
of the experiment it had at the end of the run, and that is another one when an experiment was begun meanwhile: Snap
Images begins one before its start is refused under a running acquisition. The run's folder then never got the file,
and the folder of a snap that took no image got one.
"""

import os

from tests.control.test_stage_motion_exclusion import _acquisition, _wait_until_done, scope  # noqa: F401


def _folder(mpc):
    return os.path.join(mpc.base_path, mpc.experiment_ID)


def _done(folder):
    return os.path.exists(os.path.join(folder, ".done"))


def test_the_done_file_is_in_the_runs_folder(scope):  # noqa: F811
    mpc, finished = _acquisition(scope)
    the_run = _folder(mpc)

    assert mpc.run_acquisition() is True
    _wait_until_done(mpc, finished)

    assert _done(the_run)


def test_an_experiment_begun_during_the_run_does_not_take_the_done_file(scope):  # noqa: F811
    mpc, finished = _acquisition(scope)
    the_run = _folder(mpc)
    completed = mpc._on_acquisition_completed
    begun_meanwhile = []

    def an_experiment_was_begun_meanwhile():  # as Snap Images does during the run, before its start is refused
        mpc.start_new_experiment("a snap")
        begun_meanwhile.append(_folder(mpc))
        completed()

    mpc._on_acquisition_completed = an_experiment_was_begun_meanwhile

    assert mpc.run_acquisition() is True
    _wait_until_done(mpc, finished)

    assert len(begun_meanwhile) == 1 and begun_meanwhile[0] != the_run
    assert _done(the_run)
    assert not _done(begun_meanwhile[0])
