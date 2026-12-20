"""The plate viewer's server, asked over HTTP as the page asks it."""

import http.client
import json
import logging
import os
import re
import socket
import struct
import sys
import threading
import time

import numpy as np
import pytest

from control.plate_viewer import run_reader
from control.plate_viewer import server as viewer_server
from control.plate_viewer.server import ViewerServer
from tests.control.plate_viewer import helpers

WELLS = {"A1": helpers.square_fovs(20.0, 16.0), "A2": helpers.square_fovs(29.0, 16.0), "B1": [(20.0, 25.0)]}


def wait_until(condition, timeout_s=10.0):
    end = time.time() + timeout_s
    while time.time() < end:
        value = condition()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("the condition did not become true in time")


class Client:
    def __init__(self, server):
        self.server = server

    def get(self, path, host=None, method="GET"):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=10)
        try:
            conn.putrequest(method, path, skip_host=True)
            conn.putheader("Host", host or f"127.0.0.1:{self.server.port}")
            conn.endheaders()
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            conn.close()

    def json(self, path):
        status, _, body = self.get(path)
        return status, json.loads(body)

    def framed(self, path):
        """(status, header, pixels as a flat uint16 array) of a framed binary answer."""
        status, headers, body = self.get(path)
        if status != 200:
            return status, json.loads(body), None
        assert headers["Content-Type"] == "application/octet-stream"
        (n,) = struct.unpack("<I", body[:4])
        assert (4 + n) % 4 == 0
        return status, json.loads(body[4 : 4 + n]), np.frombuffer(body[4 + n :], dtype="<u2")


@pytest.fixture
def run(tmp_path):
    folder = tmp_path / "run_a"
    helpers.write_run_yaml(folder, WELLS, nz=2, nt=2)
    return folder


@pytest.fixture
def server():
    server = ViewerServer(port=0, scan_interval_s=0.02)
    server.start()
    yield server
    server.close()


@pytest.fixture
def client(server):
    return Client(server)


@pytest.fixture
def writer(run):
    writer = helpers.PlateWriter(run_reader.load_plan(str(run)), height=32, width=40)
    yield writer
    writer.close()


def found(client, n):
    return wait_until(lambda: client.json("/api/progress?since=0")[1].get("planes_found") == n)


class TestPlanAndPage:
    def test_the_page_is_served(self, client):
        status, headers, body = client.get("/")

        assert status == 200
        assert headers["Content-Type"].startswith("text/html")
        assert body.lstrip().lower().startswith(b"<!doctype html")
        assert headers["Cache-Control"] == "no-store"

    def test_no_run_open(self, client):
        status, plan = client.json("/api/plan")

        assert status == 200
        assert plan["ready"] is False and plan["run_id"] == 0

    def test_the_plan_of_the_open_run(self, server, client, run):
        server.open_run(str(run))

        status, plan = client.json("/api/plan")

        assert status == 200
        assert plan["ready"] is True and plan["run_id"] == 1
        assert plan["name"] == "run_a"
        assert [w["name"] for w in plan["wells"]] == ["A1", "A2", "B1"]
        assert (plan["nz"], plan["nt"]) == (2, 2)

    def test_every_answer_names_the_server_that_gave_it(self, server, client, run):
        """A page left open while the viewer is started again must see that its run is not the same one."""
        other = ViewerServer(port=0, scan_interval_s=0.02)
        try:
            before = client.json("/api/plan")[1]["server"]
            server.open_run(str(run))

            assert client.json("/api/plan")[1]["server"] == before
            assert client.json("/api/progress?since=0")[1]["server"] == before
            assert other.plan_answer()["server"] != before
        finally:
            other.close()

    def test_the_plan_appears_when_the_yaml_does(self, server, client, tmp_path):
        folder = tmp_path / "later"
        folder.mkdir()
        server.open_run(str(folder))

        _, plan = client.json("/api/plan")
        assert plan["ready"] is False and "acquisition.yaml" in plan["message"]
        _, progress = client.json("/api/progress?since=0")
        assert progress["ready"] is False and progress["run_id"] == 1

        helpers.write_run_yaml(folder, WELLS)
        _, plan = client.json("/api/plan")
        assert plan["ready"] is True

    def test_a_run_that_cannot_be_shown_gets_a_message(self, server, client, tmp_path):
        folder = tmp_path / "six_d"
        helpers.write_run_yaml(folder, {"R0": [(1.0, 1.0)]}, scan_section="flexible_scan")
        (folder / "zarr" / "R0" / "acquisition.zarr").mkdir(parents=True)
        server.open_run(str(folder))

        _, plan = client.json("/api/plan")

        assert plan["ready"] is False and "one array per region" in plan["message"]

    def test_a_second_run_replaces_the_first(self, server, client, run, tmp_path):
        server.open_run(str(run))
        other = tmp_path / "run_b"
        helpers.write_run_yaml(other, {"C3": [(1.0, 1.0)]})

        server.open_run(str(other))

        _, plan = client.json("/api/plan")
        assert plan["run_id"] == 2 and plan["name"] == "run_b"
        assert [w["name"] for w in plan["wells"]] == ["C3"]


class TestProgress:
    def test_progress_follows_the_planes_on_disk(self, server, client, run, writer):
        (run / "0").mkdir()
        server.open_run(str(run))
        writer.write(0, 0, t=0, c=0, z=0)
        writer.write(0, 0, t=0, c=1, z=0)

        found(client, 2)

        _, progress = client.json("/api/progress?since=0")
        assert progress["ready"] is True and progress["run_id"] == 1
        assert progress["state"] == "acquiring"
        assert progress["frame"] == {"height": 32, "width": 40, "dtype": "uint16"}
        assert progress["changes"] == [[0, 2]]
        assert progress["newest"]["fov"] == 0 and progress["newest"]["well"] == 0
        _, later = client.json(f"/api/progress?since={progress['rev']}")
        assert later["changes"] == []

    def test_a_page_on_screen_that_asks_for_progress_is_noted(self, server, client, run):
        server.open_run(str(run))
        assert server.seconds_since_page_shown() > 1e6

        client.json("/api/progress?since=0")

        assert server.seconds_since_page_shown() < 5

    def test_a_page_that_is_covered_or_minimised_does_not_count_as_on_screen(self, server, client, run):
        server.open_run(str(run))

        status, progress = client.json("/api/progress?since=0&hidden=1")

        assert status == 200 and progress["ready"] is True  # it is answered as any other
        assert server.seconds_since_page_shown() > 1e6

    def test_the_end_of_the_run(self, server, client, run, writer):
        (run / "0").mkdir()
        server.open_run(str(run))
        writer.write(0, 0, t=0, c=0, z=0)
        (run / ".done").write_text("")

        wait_until(lambda: client.json("/api/progress?since=0")[1]["state"] == "ended")
        assert client.json("/api/progress?since=0")[1]["planes_found"] == 1


class TestPlane:
    def test_a_plane_at_full_resolution(self, server, client, run, writer):
        server.open_run(str(run))
        image = writer.write(1, 2, t=1, c=1, z=0)

        status, header, pixels = client.framed("/api/plane?run=1&well=1&fov=2&t=1&c=1&z=0&step=1")

        assert status == 200
        assert (header["height"], header["width"], header["step"]) == (32, 40, 1)
        assert (header["full_height"], header["full_width"]) == (32, 40)
        assert (header["min"], header["max"]) == (int(image.min()), int(image.max()))
        assert header["hist_bin"] == 16 and len(header["hist"]) == 4096 and sum(header["hist"]) == 32 * 40
        np.testing.assert_array_equal(pixels.reshape(32, 40), image)

    def test_a_plane_binned(self, server, client, run, writer):
        server.open_run(str(run))
        image = writer.write(0, 0, t=0, c=0, z=1)

        status, header, pixels = client.framed("/api/plane?run=1&well=0&fov=0&t=0&c=0&z=1&step=2")

        assert status == 200
        assert (header["height"], header["width"], header["step"]) == (16, 20, 2)
        assert sum(header["hist"]) == 32 * 40  # the histogram is of the whole plane
        np.testing.assert_array_equal(pixels.reshape(16, 20), run_reader.bin_mean(image, 2))

    def test_a_plane_that_was_not_imaged(self, server, client, run, writer):
        server.open_run(str(run))
        status, answer, _ = client.framed("/api/plane?run=1&well=0&fov=0&t=0&c=0&z=0&step=1")
        assert status == 404 and "not imaged" in answer["error"]

        writer.write(0, 0, t=0, c=0, z=0)
        status, answer, _ = client.framed("/api/plane?run=1&well=0&fov=0&t=0&c=1&z=0&step=1")
        assert status == 404

    @pytest.mark.parametrize(
        "query",
        [
            "well=99&fov=0&t=0&c=0&z=0&step=1",
            "well=2&fov=1&t=0&c=0&z=0&step=1",  # B1 has one FOV
            "well=0&fov=0&t=2&c=0&z=0&step=1",
            "well=0&fov=0&t=-1&c=0&z=0&step=1",
            "well=0&fov=0&t=0&c=2&z=0&step=1",
            "well=0&fov=0&t=0&c=0&z=2&step=1",
            "well=0&fov=0&t=0&c=0&z=0&step=3",
            "well=0&fov=0&t=0&c=0&z=abc&step=1",
            "well=0&fov=0&t=0&c=0&step=1",
            "well=..%2F..&fov=0&t=0&c=0&z=0&step=1",
        ],
    )
    def test_a_request_outside_the_plan_is_refused(self, server, client, run, writer, query):
        server.open_run(str(run))
        writer.write(0, 0, t=0, c=0, z=0)

        status, answer = client.json("/api/plane?run=1&" + query)

        assert status == 400 and answer["error"]

    def test_a_request_for_another_run_is_refused(self, server, client, run, writer):
        server.open_run(str(run))
        writer.write(0, 0, t=0, c=0, z=0)

        status, _ = client.json("/api/plane?run=7&well=0&fov=0&t=0&c=0&z=0&step=1")

        assert status == 409


class TestThumbs:
    def test_thumbnails_of_a_well(self, server, client, run, writer):
        (run / "0").mkdir()
        server.open_run(str(run))
        mid = writer.write(0, 0, t=0, c=0, z=1)  # the middle plane of 2 is z 1
        low = writer.write(0, 0, t=0, c=1, z=0)  # channel 1 has only z 0 so far
        found(client, 2)

        status, header, pixels = client.framed("/api/thumbs?run=1&well=0&t=0")

        assert status == 200
        assert (header["height"], header["width"], header["fovs"], header["channels"]) == (32, 40, 4, 2)
        assert header["z"] == [[1, 0], [-1, -1], [-1, -1], [-1, -1]]
        thumbs = pixels.reshape(4, 2, 32, 40)
        np.testing.assert_array_equal(thumbs[0, 0], mid)
        np.testing.assert_array_equal(thumbs[0, 1], low)
        assert not thumbs[1:].any()

    def test_a_thumbnail_moves_to_the_middle_plane_when_it_arrives(self, server, client, run, writer):
        (run / "0").mkdir()
        server.open_run(str(run))
        writer.write(0, 0, t=0, c=0, z=0)
        found(client, 1)
        assert client.framed("/api/thumbs?run=1&well=0&t=0")[1]["z"][0] == [0, -1]

        mid = writer.write(0, 0, t=0, c=0, z=1)
        found(client, 2)

        _, header, pixels = client.framed("/api/thumbs?run=1&well=0&t=0")
        assert header["z"][0] == [1, -1]
        np.testing.assert_array_equal(pixels.reshape(4, 2, 32, 40)[0, 0], mid)

    def one_well_imaged(self, server, client, run, writer, monkeypatch):
        """Well 0 with its 4 FOVs, 2 channels and 2 z planes imaged; returns (the images of the middle plane, the
        one a small picture is made from, and the sizes of the groups read)."""
        (run / "0").mkdir()
        server.open_run(str(run))
        images = {}
        for fov in range(4):
            for c in range(2):
                writer.write(0, fov, t=0, c=c, z=0)
                images[(fov, c)] = writer.write(0, fov, t=0, c=c, z=1)
        found(client, 16)
        reader = server.session.reader
        groups, read_many = [], reader.read_many
        monkeypatch.setattr(reader, "read_many", lambda planes: groups.append(len(planes)) or read_many(planes))
        monkeypatch.setattr(reader, "read", lambda *plane: pytest.fail("a plane was read by itself"))
        return images, groups

    def test_the_planes_of_a_well_are_read_in_groups(self, server, client, run, writer, monkeypatch):
        """Read one after another, a well of many FOVs and channels takes seconds: the plate cannot keep up."""
        images, groups = self.one_well_imaged(server, client, run, writer, monkeypatch)
        monkeypatch.setattr(viewer_server, "READ_TOGETHER_MAX", 3)

        status, header, pixels = client.framed("/api/thumbs?run=1&well=0&t=0")

        assert status == 200 and groups == [3, 3, 2]
        assert header["z"] == [[1, 1]] * 4
        thumbs = pixels.reshape(4, 2, 32, 40)
        for (fov, c), image in images.items():
            np.testing.assert_array_equal(thumbs[fov, c], image)

    def test_a_group_holds_no_more_frames_than_its_memory_limit(self, server, client, run, writer, monkeypatch):
        _, groups = self.one_well_imaged(server, client, run, writer, monkeypatch)
        monkeypatch.setattr(viewer_server, "READ_TOGETHER_BYTES", 2 * 32 * 40 * 2)  # two frames of 32 x 40, 16 bit

        assert client.framed("/api/thumbs?run=1&well=0&t=0")[0] == 200

        assert groups == [2, 2, 2, 2]

    def test_a_frame_bigger_than_the_memory_limit_is_still_read(self, server, client, run, writer, monkeypatch):
        _, groups = self.one_well_imaged(server, client, run, writer, monkeypatch)
        monkeypatch.setattr(viewer_server, "READ_TOGETHER_BYTES", 100)

        assert client.framed("/api/thumbs?run=1&well=0&t=0")[0] == 200

        assert groups == [1] * 8

    def test_thumbnails_asked_again_are_not_read_again(self, server, client, run, writer, monkeypatch):
        images, groups = self.one_well_imaged(server, client, run, writer, monkeypatch)
        client.framed("/api/thumbs?run=1&well=0&t=0")
        del groups[:]

        _, _, pixels = client.framed("/api/thumbs?run=1&well=0&t=0")

        assert groups == []
        np.testing.assert_array_equal(pixels.reshape(4, 2, 32, 40)[3, 1], images[(3, 1)])

    def test_thumbnails_before_the_first_image(self, server, client, run):
        server.open_run(str(run))

        status, answer = client.json("/api/thumbs?run=1&well=0&t=0")

        assert status == 404 and answer["error"]

    def test_a_big_frame_is_averaged_down(self, server, client, tmp_path):
        folder = tmp_path / "big"
        helpers.write_run_yaml(folder, {"A1": [(1.0, 1.0)]}, nz=1, nt=1)
        (folder / "0").mkdir()
        writer = helpers.PlateWriter(run_reader.load_plan(str(folder)), height=200, width=100)
        image = writer.write(0, 0, 0, 0, 0)
        server.open_run(str(folder))
        found(client, 1)

        _, header, pixels = client.framed("/api/thumbs?run=1&well=0&t=0")

        assert (header["height"], header["width"]) == (50, 25)
        np.testing.assert_array_equal(pixels.reshape(1, 2, 50, 25)[0, 0], run_reader.thumbnail(image))
        writer.close()


def small(image):
    return run_reader.bin_mean(image, 8)


class TestThumbsFromPreviews:
    """A run with Squid's previews (the middle z plane and the max over z of every stack, 8 times smaller): the
    plate's pictures are read from those."""

    def imaged(self, server, client, run, monkeypatch, height=256, width=320, previews=True):
        """Well 0 with its 4 FOVs, 2 channels and 2 z planes imaged; returns (the images by (fov, c, z), the full
        planes read in groups, the previews read as (array name, how many together))."""
        (run / "0").mkdir()
        server.open_run(str(run))
        writer = helpers.PlateWriter(run_reader.load_plan(str(run)), height=height, width=width, previews=previews)
        images = {
            (fov, c, z): writer.write(0, fov, t=0, c=c, z=z) for fov in range(4) for c in range(2) for z in range(2)
        }
        writer.close()
        found(client, 16)
        reader = server.session.reader
        full, previews_read = [], []
        read_many, read_previews = reader.read_many, reader.read_previews
        monkeypatch.setattr(reader, "read_many", lambda planes: full.append(list(planes)) or read_many(planes))
        monkeypatch.setattr(
            reader,
            "read_previews",
            lambda name, stacks: previews_read.append((name, len(stacks))) or read_previews(name, stacks),
        )
        return images, full, previews_read

    def preview_file(self, server, name, fov, c):
        plan = server.session.plan
        return os.path.join(
            plan.plate_dir, *plan.wells[0].path.split("/"), str(fov), name, "c", "0", str(c), "0", "0", "0"
        )

    def test_the_pictures_are_the_middle_planes_previews(self, server, client, run, monkeypatch):
        images, full, previews = self.imaged(server, client, run, monkeypatch)

        status, header, pixels = client.framed("/api/thumbs?run=1&well=0&t=0")

        assert status == 200 and full == []  # no full plane is read
        assert previews == [("preview_middle", 8)]  # and the previews in one go
        assert (header["height"], header["width"]) == (32, 40)
        assert header["z"] == [[1, 1]] * 4 and header["mip"] == [[False, False]] * 4
        assert header["mip_available"] is True
        thumbs = pixels.reshape(4, 2, 32, 40)
        for fov in range(4):
            for c in range(2):
                np.testing.assert_array_equal(thumbs[fov, c], small(images[(fov, c, 1)]))

    def test_the_pictures_are_the_max_projections_when_those_are_asked_for(self, server, client, run, monkeypatch):
        images, full, previews = self.imaged(server, client, run, monkeypatch)

        status, header, pixels = client.framed("/api/thumbs?run=1&well=0&t=0&mip=1")

        assert status == 200 and full == [] and previews == [("preview_mip", 8)]
        assert (header["height"], header["width"]) == (32, 40)
        assert header["mip"] == [[True, True]] * 4 and header["mip_available"] is True
        thumbs = pixels.reshape(4, 2, 32, 40)
        for fov in range(4):
            for c in range(2):
                np.testing.assert_array_equal(
                    thumbs[fov, c], np.maximum(small(images[(fov, c, 0)]), small(images[(fov, c, 1)]))
                )

    def test_a_stack_without_its_max_projection_is_shown_by_its_middle_plane(self, server, client, run, monkeypatch):
        images, full, previews = self.imaged(server, client, run, monkeypatch)
        os.remove(self.preview_file(server, "preview_mip", 3, 1))

        status, header, pixels = client.framed("/api/thumbs?run=1&well=0&t=0&mip=1")

        assert status == 200 and full == [] and previews == [("preview_mip", 8), ("preview_middle", 1)]
        assert header["mip"] == [[True, True]] * 3 + [[True, False]] and header["z"] == [[1, 1]] * 4
        thumbs = pixels.reshape(4, 2, 32, 40)
        np.testing.assert_array_equal(thumbs[3, 1], small(images[(3, 1, 1)]))
        np.testing.assert_array_equal(thumbs[3, 0], np.maximum(small(images[(3, 0, 0)]), small(images[(3, 0, 1)])))

    def test_a_stack_that_is_being_imaged_is_shown_by_its_newest_plane(self, server, client, run, monkeypatch):
        _, full, previews = self.imaged(server, client, run, monkeypatch)
        writer = helpers.PlateWriter(server.session.plan, height=256, width=320, previews=True)
        image = writer.write(1, 0, t=0, c=0, z=0)  # well 1: the first plane of its first stack, the middle one is z 1
        found(client, 17)

        status, header, pixels = client.framed("/api/thumbs?run=1&well=1&t=0&mip=1")

        assert status == 200 and full == [[(1, 0, 0, 0, 0)]]
        assert header["z"][0] == [0, -1] and header["mip"][0] == [False, False]
        np.testing.assert_array_equal(pixels.reshape(4, 2, 32, 40)[0, 0], small(image))
        writer.close()

    def test_a_middle_plane_without_its_preview_is_read_in_full(self, server, client, run, monkeypatch):
        images, full, _ = self.imaged(server, client, run, monkeypatch)
        os.remove(self.preview_file(server, "preview_middle", 3, 1))

        status, header, pixels = client.framed("/api/thumbs?run=1&well=0&t=0")

        assert status == 200 and full == [[(0, 3, 0, 1, 1)]]
        assert header["z"] == [[1, 1]] * 4
        thumbs = pixels.reshape(4, 2, 32, 40)
        for fov in range(4):
            for c in range(2):  # the same picture, whichever way it was made
                np.testing.assert_array_equal(thumbs[fov, c], small(images[(fov, c, 1)]))

    def test_a_run_without_max_projections_shows_its_middle_planes(self, server, client, run, monkeypatch):
        images, _, previews = self.imaged(server, client, run, monkeypatch, height=32, width=40, previews=False)

        status, header, pixels = client.framed("/api/thumbs?run=1&well=0&t=0&mip=1")

        assert status == 200 and header["mip_available"] is False and header["mip"] == [[False, False]] * 4
        np.testing.assert_array_equal(pixels.reshape(4, 2, 32, 40)[2, 1], images[(2, 1, 1)])

    def test_previews_bigger_than_a_picture_are_averaged_down(self, server, client, run, monkeypatch):
        images, full, _ = self.imaged(server, client, run, monkeypatch, height=1024, width=640)

        _, header, pixels = client.framed("/api/thumbs?run=1&well=0&t=0")
        _, _, mip_pixels = client.framed("/api/thumbs?run=1&well=0&t=0&mip=1")

        assert full == []
        assert (header["height"], header["width"]) == (64, 40)  # previews of 128 x 80, halved
        np.testing.assert_array_equal(
            pixels.reshape(4, 2, 64, 40)[2, 1], run_reader.thumbnail(small(images[(2, 1, 1)]))
        )
        np.testing.assert_array_equal(
            mip_pixels.reshape(4, 2, 64, 40)[2, 1],
            run_reader.thumbnail(np.maximum(small(images[(2, 1, 0)]), small(images[(2, 1, 1)]))),
        )

    @pytest.mark.parametrize("mip", ["", "&mip=1"])
    def test_pictures_asked_again_are_not_read_again(self, server, client, run, monkeypatch, mip):
        _, full, previews = self.imaged(server, client, run, monkeypatch)
        _, _, first = client.framed("/api/thumbs?run=1&well=0&t=0" + mip)
        del previews[:]

        _, _, again = client.framed("/api/thumbs?run=1&well=0&t=0" + mip)

        assert full == [] and previews == []
        np.testing.assert_array_equal(again, first)

    def test_the_two_kinds_of_picture_are_kept_apart(self, server, client, run, monkeypatch):
        images, _, _ = self.imaged(server, client, run, monkeypatch)
        client.framed("/api/thumbs?run=1&well=0&t=0&mip=1")

        _, header, pixels = client.framed("/api/thumbs?run=1&well=0&t=0")
        _, mip_header, mip_pixels = client.framed("/api/thumbs?run=1&well=0&t=0&mip=1")

        assert header["mip"] == [[False, False]] * 4 and mip_header["mip"] == [[True, True]] * 4
        np.testing.assert_array_equal(pixels.reshape(4, 2, 32, 40)[1, 0], small(images[(1, 0, 1)]))
        np.testing.assert_array_equal(
            mip_pixels.reshape(4, 2, 32, 40)[1, 0], np.maximum(small(images[(1, 0, 0)]), small(images[(1, 0, 1)]))
        )

    @pytest.mark.parametrize("mip, name", [("", "preview_middle"), ("&mip=1", "preview_mip")])
    def test_no_more_previews_are_read_together_than_the_limit(self, server, client, run, monkeypatch, mip, name):
        _, _, previews = self.imaged(server, client, run, monkeypatch)
        monkeypatch.setattr(viewer_server, "PREVIEW_READ_TOGETHER", 3)

        assert client.framed("/api/thumbs?run=1&well=0&t=0" + mip)[0] == 200

        assert previews == [(name, 3), (name, 3), (name, 2)]

    def test_nor_more_than_fit_in_the_memory_limit(self, server, client, run, monkeypatch):
        _, _, previews = self.imaged(server, client, run, monkeypatch)
        monkeypatch.setattr(viewer_server, "READ_TOGETHER_BYTES", 5 * 32 * 40 * 2)  # five previews of 32 x 40

        assert client.framed("/api/thumbs?run=1&well=0&t=0")[0] == 200

        assert previews == [("preview_middle", 5), ("preview_middle", 3)]

    def test_mip_is_0_or_1(self, server, client, run, monkeypatch):
        self.imaged(server, client, run, monkeypatch)

        assert client.framed("/api/thumbs?run=1&well=0&t=0&mip=0")[0] == 200
        assert client.framed("/api/thumbs?run=1&well=0&t=0&mip=2")[0] == 400


class TestWellPicture:
    """All the FOVs of a well in one picture per channel, each in its place: what the page shows as the whole
    well. Made from the previews where the run has them, else from the planes."""

    H, W = 512, 640  # frames whose previews are 64 x 80

    def imaged(self, server, client, run, monkeypatch, height=H, width=W, previews=True):
        return TestThumbsFromPreviews().imaged(
            server, client, run, monkeypatch, height=height, width=width, previews=previews
        )

    def test_the_previews_of_fovs_far_apart_are_put_side_by_side(self, server, client, run, monkeypatch):
        images, full, previews = self.imaged(server, client, run, monkeypatch)  # FOVs 0.7 mm apart, frames 0.24 mm

        status, header, pixels = client.framed("/api/well?run=1&well=0&t=0")

        assert status == 200 and full == [] and previews == [("preview_middle", 8)]
        assert (header["height"], header["width"], header["channels"], header["step"]) == (128, 160, 2, 8)
        assert header["fov"] == [64, 80] and header["places"] == [[0, 0], [80, 0], [0, 64], [80, 64]]
        assert header["to_scale"] is False
        assert header["z"] == [[1, 1]] * 4 and header["mip"] == [[False, False]] * 4
        picture = pixels.reshape(2, 128, 160)
        for fov, (x, y) in enumerate(header["places"]):
            for c in range(2):
                np.testing.assert_array_equal(picture[c, y : y + 64, x : x + 80], small(images[(fov, c, 1)]))

    def test_the_max_projections_when_those_are_asked_for(self, server, client, run, monkeypatch):
        images, full, previews = self.imaged(server, client, run, monkeypatch)

        status, header, pixels = client.framed("/api/well?run=1&well=0&t=0&mip=1")

        assert status == 200 and full == [] and previews == [("preview_mip", 8)]
        assert header["mip"] == [[True, True]] * 4 and header["mip_available"] is True
        picture = pixels.reshape(2, 128, 160)
        for fov, (x, y) in enumerate(header["places"]):
            for c in range(2):
                np.testing.assert_array_equal(
                    picture[c, y : y + 64, x : x + 80],
                    np.maximum(small(images[(fov, c, 0)]), small(images[(fov, c, 1)])),
                )

    def test_fovs_that_overlap_are_placed_by_their_stage_positions(self, server, client, tmp_path, monkeypatch):
        run = tmp_path / "run_overlap"
        helpers.write_run_yaml(run, WELLS, nz=2, nt=2, pixel_size_um=700 / 448)  # 0.7 mm between FOVs is 448 px
        images, _, _ = self.imaged(server, client, run, monkeypatch, height=512, width=512)

        status, header, pixels = client.framed("/api/well?run=1&well=0&t=0")

        assert status == 200 and header["to_scale"] is True
        assert header["fov"] == [64, 64] and header["places"] == [[0, 0], [56, 0], [0, 56], [56, 56]]
        assert (header["height"], header["width"]) == (120, 120)
        picture = pixels.reshape(2, 120, 120)
        for c in range(2):
            np.testing.assert_array_equal(picture[c, 56:, 56:], small(images[(3, c, 1)]))  # the last FOV, whole
            np.testing.assert_array_equal(picture[c, :56, :56], small(images[(0, c, 1)])[:56, :56])
            np.testing.assert_array_equal(picture[c, :56, 64:], small(images[(1, c, 1)])[:56, 8:])

    def test_a_run_without_previews_is_shown_by_its_planes(self, server, client, run, monkeypatch):
        images, full, previews = self.imaged(server, client, run, monkeypatch, previews=False)

        status, header, pixels = client.framed("/api/well?run=1&well=0&t=0&mip=1")

        assert status == 200 and previews == [] and sum(len(group) for group in full) == 8  # the middle planes
        assert (header["height"], header["width"], header["step"]) == (1024, 1280, 1)
        assert header["mip"] == [[False, False]] * 4 and header["mip_available"] is False
        picture = pixels.reshape(2, 1024, 1280)
        for fov, (x, y) in enumerate(header["places"]):
            for c in range(2):
                np.testing.assert_array_equal(picture[c, y : y + 512, x : x + 640], images[(fov, c, 1)])

    def test_the_planes_of_a_well_are_read_once(self, server, client, run, monkeypatch):
        """A page that follows a run asks for the well again at every new plane. A well of full frames is
        gigabytes: read again each time, the viewer would load the disk the run is saving to."""
        _, full, _ = self.imaged(server, client, run, monkeypatch, previews=False)
        _, _, first = client.framed("/api/well?run=1&well=0&t=0")
        assert sum(len(group) for group in full) == 8

        status, _, again = client.framed("/api/well?run=1&well=0&t=0")

        assert status == 200 and sum(len(group) for group in full) == 8  # nothing more is read
        np.testing.assert_array_equal(again, first)

    def test_the_parts_kept_of_a_well_hold_no_more_than_their_memory_limit(self, server, client, run, monkeypatch):
        _, full, _ = self.imaged(server, client, run, monkeypatch, previews=False)
        monkeypatch.setattr(viewer_server, "WELL_KEPT_BYTES", 3 * 512 * 640 * 2)  # three FOVs of 512 x 640, 16 bit
        _, _, first = client.framed("/api/well?run=1&well=0&t=0")

        status, _, again = client.framed("/api/well?run=1&well=0&t=0")

        assert status == 200 and sum(len(group) for group in full) == 8 + 5  # the three kept are not read again
        np.testing.assert_array_equal(again, first)

    @pytest.mark.parametrize("limit", ["WELL_BYTES", "WELL_SIDE"])
    def test_a_picture_too_large_is_averaged_down(self, server, client, run, monkeypatch, limit):
        images, _, _ = self.imaged(server, client, run, monkeypatch, previews=False)
        # Whole it is 1280 across and 2 x 1024 x 1280 x 2 bytes: the limit allows half of that across.
        monkeypatch.setattr(viewer_server, limit, {"WELL_BYTES": 1024 * 1280 * 4 // 4, "WELL_SIDE": 700}[limit])

        status, header, pixels = client.framed("/api/well?run=1&well=0&t=0")

        assert status == 200 and (header["height"], header["width"], header["step"]) == (512, 640, 2)
        assert header["fov"] == [256, 320] and header["places"] == [[0, 0], [320, 0], [0, 256], [320, 256]]
        np.testing.assert_array_equal(
            pixels.reshape(2, 512, 640)[1, 256:, 320:], run_reader.bin_mean(images[(3, 1, 1)], 2)
        )

    def test_previews_too_large_together_are_averaged_down(self, server, client, run, monkeypatch):
        images, full, _ = self.imaged(server, client, run, monkeypatch)
        monkeypatch.setattr(viewer_server, "WELL_BYTES", 128 * 160 * 4 // 4)

        status, header, pixels = client.framed("/api/well?run=1&well=0&t=0")

        assert status == 200 and full == [] and (header["height"], header["width"], header["step"]) == (64, 80, 16)
        np.testing.assert_array_equal(
            pixels.reshape(2, 64, 80)[0, :32, 40:], run_reader.bin_mean(small(images[(1, 0, 1)]), 2)
        )

    def test_a_stack_without_a_preview_is_shown_by_its_plane(self, server, client, run, monkeypatch):
        images, full, _ = self.imaged(server, client, run, monkeypatch)
        previews_of = TestThumbsFromPreviews().preview_file
        os.remove(previews_of(server, "preview_mip", 1, 0))  # FOV 1, channel 0: no max projection
        os.remove(previews_of(server, "preview_mip", 2, 1))  # FOV 2, channel 1: neither preview
        os.remove(previews_of(server, "preview_middle", 2, 1))

        status, header, pixels = client.framed("/api/well?run=1&well=0&t=0&mip=1")

        assert status == 200
        assert header["mip"] == [[True, True], [False, True], [True, False], [True, True]]
        assert header["z"] == [[1, 1]] * 4
        assert full == [[(0, 2, 0, 1, 1)]]  # one full plane is read
        picture = pixels.reshape(2, 128, 160)
        np.testing.assert_array_equal(picture[0, :64, 80:], small(images[(1, 0, 1)]))
        np.testing.assert_array_equal(picture[1, 64:, :80], small(images[(2, 1, 1)]))

    def test_fovs_not_imaged_yet_are_left_empty(self, server, client, run, writer):
        (run / "0").mkdir()
        (run / "1").mkdir()  # the run is at its second time point
        server.open_run(str(run))
        writer.write(0, 2, t=1, c=0, z=0)
        mid = writer.write(0, 2, t=1, c=0, z=1)
        low = writer.write(0, 2, t=1, c=1, z=0)  # channel 1 has only z 0 so far
        found(client, 3)

        status, header, pixels = client.framed("/api/well?run=1&well=0&t=1")

        assert status == 200 and (header["height"], header["width"], header["step"]) == (64, 80, 1)
        assert header["z"] == [[-1, -1], [-1, -1], [1, 0], [-1, -1]]
        picture = pixels.reshape(2, 64, 80).copy()
        np.testing.assert_array_equal(picture[0, 32:, :40], mid)
        np.testing.assert_array_equal(picture[1, 32:, :40], low)
        picture[:, 32:, :40] = 0
        assert not picture.any()

    def test_the_picture_is_not_kept_by_the_server(self, server, client, run, monkeypatch):
        """It is large (a well of 13 FOVs and 5 channels: 14 MB): the page keeps what it shows."""
        self.imaged(server, client, run, monkeypatch)

        assert client.framed("/api/well?run=1&well=0&t=0")[0] == 200

        assert len(server.session._thumbs) == 0

    def test_the_plates_small_pictures_are_as_before(self, server, client, run, monkeypatch):
        images, _, _ = self.imaged(server, client, run, monkeypatch)
        assert client.framed("/api/well?run=1&well=0&t=0")[0] == 200

        status, header, pixels = client.framed("/api/thumbs?run=1&well=0&t=0")

        assert status == 200 and (header["height"], header["width"]) == (32, 40)  # 64 x 80 halved to fit 64
        np.testing.assert_array_equal(
            pixels.reshape(4, 2, 32, 40)[3, 1], run_reader.thumbnail(small(images[(3, 1, 1)]), 64)
        )

    @pytest.mark.parametrize("query", ["well=99&t=0", "well=0&t=2", "well=0", "well=0&t=0&mip=2", "well=x&t=0"])
    def test_a_request_outside_the_plan_is_refused(self, server, client, run, writer, query):
        server.open_run(str(run))
        writer.write(0, 0, t=0, c=0, z=0)

        status, answer = client.json("/api/well?run=1&" + query)

        assert status == 400 and answer["error"]

    def test_a_request_for_another_run_is_refused(self, server, client, run, writer):
        server.open_run(str(run))
        writer.write(0, 0, t=0, c=0, z=0)

        assert client.json("/api/well?run=7&well=0&t=0")[0] == 409

    def test_a_well_of_a_run_with_nothing_imaged_is_not_there(self, server, client, run):
        server.open_run(str(run))

        status, answer = client.json("/api/well?run=1&well=0&t=0")

        assert status == 404 and answer["error"] == "nothing imaged yet"


REGIONS = {"R0": helpers.square_fovs(20.0, 16.0), "R1": [(31.0, 16.0)]}


class TestRegionRun:
    """A run that is not a plate (here the flexible tab's, saved in zarr/<region>/fov_<n>.ome.zarr) is answered
    as a plate run is: the page asks for a region by its index, as it asks for a well."""

    @pytest.fixture
    def run(self, tmp_path):
        folder = tmp_path / "run_r"
        helpers.write_run_yaml(folder, REGIONS, nz=2, nt=1, scan_section="flexible_scan", xy_mode="Current Position")
        return folder

    def imaged(self, server, client, run):
        """Every plane of R0's FOV 2 and of R1, with their previews."""
        os.makedirs(run / "0")
        writer = helpers.PlateWriter(run_reader.load_plan(str(run)), height=64, width=80, previews=True, by_region=True)
        images = {
            (w, f, c, z): writer.write(w, f, 0, c, z) for w, f in ((0, 2), (1, 0)) for c in (0, 1) for z in (0, 1)
        }
        writer.close()
        server.open_run(str(run))
        found(client, 8)
        return images

    def test_the_plan_says_that_it_is_a_list_of_regions(self, server, client, run):
        server.open_run(str(run))

        status, plan = client.json("/api/plan")

        assert status == 200 and plan["ready"] is True
        assert plan["kind"] == "regions" and plan["plate"] is None
        assert [(w["name"], w["row"], w["col"], len(w["fovs"])) for w in plan["wells"]] == [
            ("R0", None, None, 4),
            ("R1", None, None, 1),
        ]

    def test_its_planes_are_found_and_given(self, server, client, run):
        images = self.imaged(server, client, run)

        status, header, pixels = client.framed("/api/plane?run=1&well=1&fov=0&t=0&c=1&z=0&step=1")

        assert status == 200 and (header["height"], header["width"]) == (64, 80)
        np.testing.assert_array_equal(pixels.reshape(64, 80), images[(1, 0, 1, 0)])
        assert client.framed("/api/plane?run=1&well=0&fov=0&t=0&c=0&z=0&step=1")[0] == 404  # not imaged

    def test_its_small_pictures_and_the_picture_of_a_whole_region(self, server, client, run):
        images = self.imaged(server, client, run)

        status, header, pixels = client.framed("/api/thumbs?run=1&well=0&t=0&mip=1")

        assert status == 200 and (header["height"], header["width"]) == (8, 10)
        assert header["z"] == [[-1, -1], [-1, -1], [1, 1], [-1, -1]]
        pictures = pixels.reshape(4, 2, 8, 10)
        for c in (0, 1):
            np.testing.assert_array_equal(
                pictures[2, c], np.maximum(small(images[(0, 2, c, 0)]), small(images[(0, 2, c, 1)]))
            )

        status, header, pixels = client.framed("/api/well?run=1&well=0&t=0")

        assert status == 200 and header["places"] == [[0, 0], [10, 0], [0, 8], [10, 8]]
        np.testing.assert_array_equal(pixels.reshape(2, 16, 20)[1, 8:16, 0:10], small(images[(0, 2, 1, 1)]))


class TestRefusals:
    def test_a_host_that_is_not_this_server(self, server, client, run):
        server.open_run(str(run))

        assert client.get("/api/plan", host="evil.example")[0] == 403
        assert client.get("/api/plan", host=f"evil.example:{server.port}")[0] == 403
        assert client.get("/api/plan", host="127.0.0.1:1")[0] == 403
        assert client.get("/", host="evil.example")[0] == 403
        assert client.get("/api/plan", host=f"localhost:{server.port}")[0] == 200

    def test_an_address_that_does_not_exist(self, client):
        assert client.get("/api/nothing")[0] == 404
        assert client.get("/acquisition.yaml")[0] == 404
        assert client.get("/../server.py")[0] == 404

    def test_only_get_is_answered(self, client):
        assert client.get("/api/plan", method="POST")[0] in (405, 501)


def reset(sock):
    """Close a socket the hard way: the other end gets a connection reset, not the end of the input."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh" if sys.platform == "win32" else "ii", 1, 0))
    sock.close()


def whole_answer(sock) -> bytes:
    """Read one whole answer from a connection that stays open; returns its head. The head and the body are sent
    separately, so one recv may hold only the head."""
    data = b""
    while b"\r\n\r\n" not in data:
        data += sock.recv(65536)
    head, _, body = data.partition(b"\r\n\r\n")
    length = int(re.search(rb"content-length: *(\d+)", head, re.IGNORECASE).group(1))
    while len(body) < length:
        body += sock.recv(65536)
    return head


class TestAPageThatGoesAway:
    """A browser drops connections all the time: a request it no longer needs, a kept-open connection it closes.
    On Windows each of these reaches the server as an error (WinError 10053 or 10054), where elsewhere most read
    as the end of the input. None is a fault of the viewer, so none is reported."""

    def test_a_connection_reset_between_two_requests_is_not_reported(self, server, capsys):
        # Set when the server has finished with the connection, however it learned of the reset: as an error
        # while it waits for the next request, or (Linux, when the reset comes during a send) as the end of the input.
        finished = threading.Event()
        shutdown_request = server._httpd.shutdown_request
        server._httpd.shutdown_request = lambda request: (shutdown_request(request), finished.set())
        sock = socket.create_connection(("127.0.0.1", server.port), timeout=10)
        sock.sendall(f"GET /api/plan HTTP/1.1\r\nHost: 127.0.0.1:{server.port}\r\n\r\n".encode("ascii"))
        head = whole_answer(sock)  # all of it: the server now waits for the next request on this connection
        assert head.startswith(b"HTTP/1.1 200")

        reset(sock)

        assert finished.wait(10)
        assert capsys.readouterr().err == ""

    @pytest.mark.parametrize(
        "error",
        [
            ConnectionAbortedError(10053, "An established connection was aborted by the software in your host machine"),
            ConnectionResetError(10054, "An existing connection was forcibly closed by the remote host"),
            BrokenPipeError(32, "Broken pipe"),
        ],
        ids=lambda error: type(error).__name__,
    )
    def test_whatever_the_platform_calls_it(self, server, capsys, error):
        try:
            raise error
        except ConnectionError:
            server._httpd.handle_error(None, ("127.0.0.1", 50000))

        assert capsys.readouterr().err == ""

    def test_any_other_failure_is_still_reported(self, server, capsys):
        try:
            raise ValueError("not about the connection")
        except ValueError:
            server._httpd.handle_error(None, ("127.0.0.1", 50000))

        assert "ValueError: not about the connection" in capsys.readouterr().err

    def test_an_answer_the_page_no_longer_takes_is_not_an_error(self, server, caplog):
        sent = []

        def send_to_a_page_that_went_away(status, content_type, body):
            sent.append(status)
            raise ConnectionAbortedError(10053, "An established connection was aborted")

        handler = object.__new__(server._httpd.RequestHandlerClass)  # no socket: do_GET is called directly
        handler.server = server._httpd
        handler.path = "/api/plan"
        handler.headers = {"Host": f"127.0.0.1:{server.port}"}
        handler._send = send_to_a_page_that_went_away

        with caplog.at_level(logging.ERROR):
            handler.do_GET()

        assert sent == [200]  # and no second answer is tried on the dead connection
        assert [record.getMessage() for record in caplog.records] == []


def test_a_busy_port_is_replaced_by_a_free_one():
    busy = socket.socket()
    busy.bind(("127.0.0.1", 0))
    busy.listen(1)
    try:
        server = ViewerServer(port=busy.getsockname()[1])
        try:
            assert server.port != busy.getsockname()[1]
            assert server.url == f"http://127.0.0.1:{server.port}/"
        finally:
            server.close()
    finally:
        busy.close()


def test_two_viewers_never_share_a_port():
    first = ViewerServer(port=0)
    try:
        second = ViewerServer(port=first.port)
        try:
            assert second.port != first.port
        finally:
            second.close()
    finally:
        first.close()


def test_a_port_in_use_is_not_taken_again_on_windows():
    # With SO_REUSEADDR set, Windows lets a second server bind a port that is in use, and both get requests.
    # Elsewhere the option only allows a port to be used again right after its server has closed.
    assert viewer_server.reuses_address("win32") is False
    assert viewer_server.reuses_address("linux") is True
    assert viewer_server.reuses_address("darwin") is True
