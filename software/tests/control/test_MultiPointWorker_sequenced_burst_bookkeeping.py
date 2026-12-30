"""What a hardware-sequenced burst leaves for the user besides its frames, where the software path leaves it
per image: the channel the live controls show, and the time of each plane in coordinates.csv.

The software path tells the GUI every channel it selects and writes a plane's coordinates row when the plane
has been imaged. A burst is one command, so both happen around it: the channel of a single-channel burst is
told when the camera and the filter are set up for it, and the rows, written once the burst is validated,
carry the time each plane's last frame arrived.
"""

import dataclasses
from datetime import datetime
from unittest.mock import MagicMock, call

import pandas as pd

from control.core.multi_point_worker import MultiPointWorker
from tests.control.test_MultiPointWorker_sequenced_z_first import NZ, A, B, _worker

T0 = 1_800_000_000.0  # the first frame of every burst arrives at T0, each later one a second after the one before


def _with_frame_arrival_times(w):
    """The fixture's burst runner, with a known arrival time on every frame (the real one stamps time.time())."""
    run = w._run_sequenced_burst

    def timed(captures, stack_start, channel):
        frames, reason = run(captures, stack_start, channel)
        return [
            (frame, dataclasses.replace(info, capture_time=T0 + n)) for n, (frame, info) in enumerate(frames)
        ], reason

    w._run_sequenced_burst = timed
    return w


def _row_times(w):
    return [c.kwargs["time_s"] for c in w.update_coordinates_dataframe.call_args_list]


def test_a_single_channel_burst_tells_the_gui_its_channel():
    w = _worker([A, B], "Z FIRST")

    w._acquire_sequenced_stack("A1", "/tmp", 0, af_succeeded=True)

    assert w.callbacks.signal_current_configuration.call_args_list == [call(A), call(B)]


def test_a_burst_of_several_channels_has_no_one_channel_to_tell():
    w = _worker([A, B], "CHANNEL FIRST")

    w._acquire_sequenced_stack("A1", "/tmp", 0, af_succeeded=True)

    w.callbacks.signal_current_configuration.assert_not_called()


def test_a_channel_first_plane_is_recorded_when_its_last_channel_arrived():
    w = _with_frame_arrival_times(_worker([A, B], "CHANNEL FIRST"))

    w._acquire_sequenced_stack("A1", "/tmp", 0, af_succeeded=True)

    # frames arrive z outer, channels inner: plane z is done with frame 2z + 1
    assert _row_times(w) == [T0 + 2 * z + 1 for z in range(NZ)]


def test_a_z_first_plane_is_recorded_when_the_first_channels_frame_arrived():
    """The rows are written in the first channel's pass only, as the software Z FIRST loop writes them."""
    w = _with_frame_arrival_times(_worker([A, B], "Z FIRST"))

    w._acquire_sequenced_stack("A1", "/tmp", 0, af_succeeded=True)

    assert _row_times(w) == [T0 + z for z in range(NZ)]


def _bare_worker():
    w = MultiPointWorker.__new__(MultiPointWorker)
    w.use_piezo = False
    w.coordinates_pd = pd.DataFrame()
    return w


def test_a_coordinates_row_carries_the_time_it_is_given():
    w = _bare_worker()

    w.update_coordinates_dataframe("A1", 0, MagicMock(x_mm=1.0, y_mm=2.0, z_mm=3.0), fov=0, time_s=T0 + 0.25)

    assert list(w.coordinates_pd["time"]) == [datetime.fromtimestamp(T0 + 0.25).strftime("%Y-%m-%d_%H-%M-%S.%f")]


def test_a_coordinates_row_without_a_time_is_stamped_when_it_is_written():
    w = _bare_worker()
    before = datetime.now()

    w.update_coordinates_dataframe("A1", 0, MagicMock(x_mm=1.0, y_mm=2.0, z_mm=3.0), fov=0)

    written = datetime.strptime(w.coordinates_pd["time"][0], "%Y-%m-%d_%H-%M-%S.%f")
    assert before <= written <= datetime.now()
