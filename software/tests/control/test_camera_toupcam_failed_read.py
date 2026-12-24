"""A frame the ToupCam SDK could not hand over is not delivered.

PullImageV2 raises when it cannot give the frame it announced (the SDK's HRESULT errors). The read buffer then still
holds the image before it. The callback logged the error and went on: the old image went out as a new frame, with
the next frame id, and an acquisition saved it under the next plane's or channel's name.
"""

import numpy as np

import control.toupcam as toupcam
from squid.abc import CameraPixelFormat
from tests.control.toupcam_test_utils import make_callback_camera

WIDTH, HEIGHT = 4, 2


def _camera_whose_second_read_fails():
    """The first exposure's image is in the read buffer; the read of the second one fails and leaves it there."""
    reads = []

    def on_pull(cam):
        reads.append(len(reads))
        if len(reads) == 2:
            raise toupcam.HRESULTException(toupcam.E_FAIL)

    cam, _ = make_callback_camera(CameraPixelFormat.MONO8, bytes(range(WIDTH * HEIGHT)), WIDTH, HEIGHT, on_pull=on_pull)
    delivered = []
    cam._propogate_frame = delivered.append
    return cam, delivered


def test_a_frame_the_sdk_could_not_hand_over_is_not_delivered():
    cam, delivered = _camera_whose_second_read_fails()

    cam._on_frame_callback()
    cam._on_frame_callback()

    assert [frame.frame_id for frame in delivered] == [1], "the image before must not go out again as frame 2"


def test_the_frame_after_a_failed_read_is_delivered_with_the_next_frame_id():
    """The failed read takes no frame id: the ids of the frames that are delivered stay consecutive, and the camera's
    current frame is still the last one that was read."""
    cam, delivered = _camera_whose_second_read_fails()

    cam._on_frame_callback()
    cam._on_frame_callback()
    assert cam._current_frame is delivered[0]
    cam._on_frame_callback()

    assert [frame.frame_id for frame in delivered] == [1, 2]
    assert np.array_equal(delivered[1].frame, np.arange(WIDTH * HEIGHT, dtype=np.uint8).reshape(HEIGHT, WIDTH))


def test_a_failed_read_still_frees_the_camera_for_the_next_software_trigger():
    """The trigger's frame is lost, not on its way: the next trigger must not wait for it."""
    cam, _ = _camera_whose_second_read_fails()

    cam._on_frame_callback()
    cam._trigger_sent = True
    cam._on_frame_callback()

    assert cam._trigger_sent is False
