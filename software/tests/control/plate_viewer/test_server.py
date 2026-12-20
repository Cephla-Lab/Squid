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

    def test_a_run_that_is_not_a_plate_run_gets_a_message(self, server, client, tmp_path):
        folder = tmp_path / "flexible"
        helpers.write_run_yaml(folder, WELLS, scan_section="flexible_scan")
        server.open_run(str(folder))

        _, plan = client.json("/api/plan")

        assert plan["ready"] is False and "not a plate run" in plan["message"]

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

    def test_a_page_that_asks_for_progress_is_seen(self, server, client, run):
        server.open_run(str(run))
        assert server.seconds_since_page_seen() > 1e6

        client.json("/api/progress?since=0")

        assert server.seconds_since_page_seen() < 5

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


class TestThumbsFromSmallCopies:
    """A run whose planes Squid also wrote 8 times smaller: the plate's pictures are read from those."""

    def imaged(self, server, client, run, monkeypatch, height=256, width=320):
        """Well 0 with its 4 FOVs, 2 channels and 2 z planes imaged, each plane with its small copy; returns (the
        images of the middle plane, the full planes read in groups, the sizes of the groups of small copies read)."""
        (run / "0").mkdir()
        server.open_run(str(run))
        writer = helpers.PlateWriter(run_reader.load_plan(str(run)), height=height, width=width, small_copy=True)
        images = {}
        for fov in range(4):
            for c in range(2):
                writer.write(0, fov, t=0, c=c, z=0)
                images[(fov, c)] = writer.write(0, fov, t=0, c=c, z=1)
        writer.close()
        found(client, 16)
        reader = server.session.reader
        full, small = [], []
        read_many, read_small_many = reader.read_many, reader.read_small_many
        monkeypatch.setattr(reader, "read_many", lambda planes: full.append(list(planes)) or read_many(planes))
        monkeypatch.setattr(
            reader, "read_small_many", lambda planes: small.append(len(planes)) or read_small_many(planes)
        )
        return images, full, small

    def test_the_pictures_are_the_small_copies(self, server, client, run, monkeypatch):
        images, full, small = self.imaged(server, client, run, monkeypatch)

        status, header, pixels = client.framed("/api/thumbs?run=1&well=0&t=0")

        assert status == 200 and full == [] and small == [8]  # no full plane is read, the small ones in one go
        assert (header["height"], header["width"]) == (32, 40)
        assert header["z"] == [[1, 1]] * 4
        thumbs = pixels.reshape(4, 2, 32, 40)
        for (fov, c), image in images.items():
            np.testing.assert_array_equal(thumbs[fov, c], run_reader.bin_mean(image, 8))

    def test_small_copies_bigger_than_a_picture_are_averaged_down(self, server, client, run, monkeypatch):
        images, full, _ = self.imaged(server, client, run, monkeypatch, height=1024, width=640)

        _, header, pixels = client.framed("/api/thumbs?run=1&well=0&t=0")

        assert full == []
        assert (header["height"], header["width"]) == (64, 40)  # 128 x 80 small copies, halved
        np.testing.assert_array_equal(
            pixels.reshape(4, 2, 64, 40)[2, 1], run_reader.thumbnail(run_reader.bin_mean(images[(2, 1)], 8))
        )

    def test_a_plane_without_its_small_copy_is_read_in_full(self, server, client, run, monkeypatch):
        images, full, _ = self.imaged(server, client, run, monkeypatch)
        plan = server.session.plan
        os.remove(os.path.join(plan.plate_dir, *plan.wells[0].path.split("/"), "3", "1", "c", "0", "1", "1", "0", "0"))

        status, header, pixels = client.framed("/api/thumbs?run=1&well=0&t=0")

        assert status == 200 and full == [[(0, 3, 0, 1, 1)]]
        assert header["z"] == [[1, 1]] * 4
        thumbs = pixels.reshape(4, 2, 32, 40)
        for (fov, c), image in images.items():  # the same picture, whichever way it was made
            np.testing.assert_array_equal(thumbs[fov, c], run_reader.bin_mean(image, 8))

    def test_pictures_asked_again_are_not_read_again(self, server, client, run, monkeypatch):
        images, full, small = self.imaged(server, client, run, monkeypatch)
        client.framed("/api/thumbs?run=1&well=0&t=0")
        del small[:]

        _, _, pixels = client.framed("/api/thumbs?run=1&well=0&t=0")

        assert full == [] and small == []
        np.testing.assert_array_equal(pixels.reshape(4, 2, 32, 40)[3, 1], run_reader.bin_mean(images[(3, 1)], 8))

    def test_no_more_small_copies_are_read_together_than_the_limit(self, server, client, run, monkeypatch):
        _, _, small = self.imaged(server, client, run, monkeypatch)
        monkeypatch.setattr(viewer_server, "SMALL_READ_TOGETHER", 3)

        assert client.framed("/api/thumbs?run=1&well=0&t=0")[0] == 200

        assert small == [3, 3, 2]

    def test_nor_more_than_fit_in_the_memory_limit(self, server, client, run, monkeypatch):
        _, _, small = self.imaged(server, client, run, monkeypatch)
        monkeypatch.setattr(viewer_server, "READ_TOGETHER_BYTES", 5 * 32 * 40 * 2)  # five small copies of 32 x 40

        assert client.framed("/api/thumbs?run=1&well=0&t=0")[0] == 200

        assert small == [5, 3]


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
