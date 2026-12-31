"""A save job that failed part-way is run again (JobRunner makes it so). Running it again must leave the file as
one successful run would have, with every image saved before it still there."""

import errno
import json
import os
import shutil
import time

import numpy as np
import pytest
import tifffile

import squid.abc
from control._def import FileSavingOption
from control.core import utils_ome_tiff_writer as ome_tiff_writer
from control.core.job_processing import (
    AcquisitionInfo,
    CaptureInfo,
    JobCannotSucceed,
    JobImage,
    SaveImageJob,
    SaveOMETiffJob,
    SaveSettings,
    SaveZarrJob,
    TiffPageAppend,
    ZarrWriterInfo,
)
from control.models import AcquisitionChannel, CameraSettings, IlluminationSettings


def _channel(name="BF LED matrix full"):
    return AcquisitionChannel(
        name=name,
        display_color="#FFFFFF",
        camera=1,
        illumination_settings=IlluminationSettings(illumination_channel=name, intensity=5.0),
        camera_settings=CameraSettings(exposure_time_ms=10.0, gain_mode=1.0),
        z_offset_um=0.0,
    )


def _info(save_directory, time_point=0, z=0, c=0, region="A1", fov=0):
    return CaptureInfo(
        position=squid.abc.Pos(x_mm=1.0, y_mm=2.0, z_mm=3.0, theta_rad=None),
        z_index=z,
        capture_time=time.time(),
        configuration=_channel(f"channel {c}"),
        save_directory=str(save_directory),
        file_id=f"{region}_{fov}_{z}",
        region_id=region,
        fov=fov,
        configuration_idx=c,
        z_piezo_um=None,
        time_point=time_point,
    )


def _page(i):
    return np.full((64, 80), 1000 * (i + 1), np.uint16)


def _page_values(path):
    with tifffile.TiffFile(path) as tif:
        return [int(page.asarray()[0, 0]) for page in tif.pages]


class _FailingDisk:
    """Makes the n-th write of tifffile to its file fail, as a disk that fills up or a drive that goes."""

    def __init__(self, monkeypatch):
        self.writes = 0
        self.fail_at = None
        for name in ("write", "write_array"):
            monkeypatch.setattr(tifffile.FileHandle, name, self._counting(getattr(tifffile.FileHandle, name)))

    def _counting(self, write):
        def counted(handle, *args, **kwargs):
            self.writes += 1
            if self.writes == self.fail_at:
                raise OSError(errno.ENOSPC, "No space left on device")
            return write(handle, *args, **kwargs)

        return counted

    def count(self, action) -> int:
        self.writes, self.fail_at = 0, None
        action()
        return self.writes

    def fail(self, at: int, action) -> None:
        self.writes, self.fail_at = 0, at
        with pytest.raises(OSError, match="No space left"):
            action()
        self.fail_at = None


COMPRESSION = [{}, {"compression": "zlib", "compressionargs": {"level": 1}, "predictor": True}]


@pytest.mark.parametrize("kwargs", COMPRESSION, ids=["plain", "compressed"])
def test_a_page_whose_append_failed_anywhere_is_appended_again(tmp_path, monkeypatch, kwargs):
    disk = _FailingDisk(monkeypatch)
    two_pages = tmp_path / "two_pages.tiff"
    for i in range(2):
        TiffPageAppend().write(str(two_pages), _page(i), **kwargs)
    assert _page_values(two_pages) == [1000, 2000]
    probe = tmp_path / "probe.tiff"
    shutil.copy(two_pages, probe)
    writes = disk.count(lambda: TiffPageAppend().write(str(probe), _page(2), **kwargs))
    assert writes >= 3

    for at in range(1, writes + 1):
        stack = tmp_path / f"stack_{at}.tiff"
        shutil.copy(two_pages, stack)
        append = TiffPageAppend()  # one job's, across its attempts
        disk.fail(at, lambda: append.write(str(stack), _page(2), **kwargs))
        # The failed attempt took itself back: were the save never made again, the two pages are readable.
        assert stack.read_bytes() == two_pages.read_bytes(), f"write {at}"
        append.write(str(stack), _page(2), **kwargs)
        assert _page_values(stack) == [1000, 2000, 3000], f"write {at}"
        TiffPageAppend().write(str(stack), _page(3), **kwargs)  # and the next job's page goes in after it
        assert _page_values(stack) == [1000, 2000, 3000, 4000], f"write {at}"


def test_a_failed_append_that_could_not_be_taken_back_at_once_is_taken_back_by_the_next_attempt(tmp_path, monkeypatch):
    """The drive is gone, so the file cannot be put right when the attempt fails. It is, before the next."""
    disk = _FailingDisk(monkeypatch)
    stack = tmp_path / "stack.tiff"
    for i in range(2):
        TiffPageAppend().write(str(stack), _page(i))
    shutil.copy(stack, tmp_path / "probe.tiff")
    writes = disk.count(lambda: TiffPageAppend().write(str(tmp_path / "probe.tiff"), _page(2)))
    before = stack.read_bytes()
    append = TiffPageAppend()
    monkeypatch.setattr(TiffPageAppend, "_undo_now", lambda self: None)
    disk.fail(writes, lambda: append.write(str(stack), _page(2)))
    with pytest.raises(IndexError):  # torn: not one page of it can be read
        _page_values(stack)
    assert stack.read_bytes() != before
    append.write(str(stack), _page(2))
    assert _page_values(stack) == [1000, 2000, 3000]


@pytest.mark.parametrize("kwargs", COMPRESSION, ids=["plain", "compressed"])
def test_the_first_page_of_a_file_is_written_again_after_a_failure(tmp_path, monkeypatch, kwargs):
    disk = _FailingDisk(monkeypatch)
    writes = disk.count(lambda: TiffPageAppend().write(str(tmp_path / "probe.tiff"), _page(0), **kwargs))
    for at in range(1, writes + 1):
        stack = tmp_path / f"stack_{at}.tiff"
        append = TiffPageAppend()
        disk.fail(at, lambda: append.write(str(stack), _page(0), **kwargs))
        assert not stack.exists(), "nothing half-written is left"
        append.write(str(stack), _page(0), **kwargs)
        TiffPageAppend().write(str(stack), _page(1), **kwargs)
        assert _page_values(stack) == [1000, 2000], f"write {at}"


def test_an_existing_file_that_cannot_be_read_is_not_begun_anew(tmp_path, monkeypatch):
    """tifffile's own append starts a new file in place of one that it cannot read when it opens it: the pages
    saved so far are gone, and the save reports success."""
    stack = tmp_path / "stack.tiff"
    for i in range(2):
        TiffPageAppend().write(str(stack), _page(i))
    before = stack.read_bytes()

    reads = []
    read_tiff = tifffile.TiffFile.__init__

    def unreadable_the_first_time(self, *args, **kwargs):
        reads.append(args)
        if len(reads) == 1:  # the writer's look at the file
            raise OSError(errno.EIO, "Input/output error")
        return read_tiff(self, *args, **kwargs)

    monkeypatch.setattr(tifffile.TiffFile, "__init__", unreadable_the_first_time)
    append = TiffPageAppend()
    with pytest.raises(OSError, match="could not be read to append"):
        append.write(str(stack), _page(2))
    assert len(reads) == 1
    assert stack.read_bytes() == before, "the two pages are as they were"
    append.write(str(stack), _page(2))
    assert _page_values(stack) == [1000, 2000, 3000]


def test_a_file_that_appears_where_a_new_one_was_to_begin_is_neither_written_over_nor_removed(tmp_path, monkeypatch):
    """The folder was away when the job looked and came back with the file in it."""
    stack = tmp_path / "stack.tiff"
    for i in range(3):
        TiffPageAppend().write(str(stack), _page(i))
    before = stack.read_bytes()
    append = TiffPageAppend()
    stat = os.stat
    looks = []

    def not_there_at_first(path, *args, **kwargs):
        if str(path) == str(stack) and not looks:
            looks.append(path)
            raise FileNotFoundError(path)
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", not_there_at_first)
    with pytest.raises(FileExistsError):
        append.write(str(stack), _page(3))
    assert looks
    assert stack.read_bytes() == before, "a file that this job did not create is not removed when the job fails"
    append.write(str(stack), _page(3))  # the next attempt sees it, and appends
    assert _page_values(stack) == [1000, 2000, 3000, 4000]


@pytest.mark.parametrize("bigtiff", [False, True], ids=["classic", "bigtiff"])
@pytest.mark.parametrize("kwargs", COMPRESSION, ids=["plain", "compressed"])
def test_a_read_that_fails_while_the_pages_are_looked_up_loses_no_page(tmp_path, monkeypatch, kwargs, bigtiff):
    """tifffile takes a page that it cannot read past for the last one, and links the new page there: the pages
    behind it are gone and the save reports success. Each read of the append is made to fail in turn."""
    three_pages = tmp_path / "three_pages.tiff"
    tifffile.imwrite(three_pages, _page(0), bigtiff=bigtiff, **kwargs)
    for i in range(1, 3):
        TiffPageAppend().write(str(three_pages), _page(i), **kwargs)
    with tifffile.TiffFile(three_pages) as tif:
        assert tif.is_bigtiff == bigtiff
    read = tifffile.FileHandle.read
    state = {"reads": 0, "fail_at": None}

    def counted(handle, *args, **kwargs):
        state["reads"] += 1
        if state["reads"] == state["fail_at"]:
            raise OSError(errno.EIO, "Input/output error")
        return read(handle, *args, **kwargs)

    monkeypatch.setattr(tifffile.FileHandle, "read", counted)
    probe = tmp_path / "probe.tiff"
    shutil.copy(three_pages, probe)
    TiffPageAppend().write(str(probe), _page(3), **kwargs)
    reads = state["reads"]
    assert reads >= 6

    refused = 0
    for at in range(1, reads + 1):
        stack = tmp_path / f"stack_{at}.tiff"
        shutil.copy(three_pages, stack)
        before = stack.read_bytes()
        append = TiffPageAppend()
        state.update(reads=0, fail_at=at)
        try:
            append.write(str(stack), _page(3), **kwargs)
        except OSError:
            refused += 1
            state["fail_at"] = None
            assert stack.read_bytes() == before, f"read {at}: the three pages are as they were"
            append.write(str(stack), _page(3), **kwargs)
        state["fail_at"] = None
        assert _page_values(stack) == [1000, 2000, 3000, 4000], f"read {at}"
    assert refused >= 3, "the reads that tifffile swallows are among them"


def test_a_page_that_another_job_appended_after_a_failed_attempt_is_kept(tmp_path, monkeypatch):
    """A failed attempt takes itself back at once. What the next attempt finds in the file is then not its own
    to take back."""
    disk = _FailingDisk(monkeypatch)
    stack = tmp_path / "stack.tiff"
    for i in range(2):
        TiffPageAppend().write(str(stack), _page(i))
    shutil.copy(stack, tmp_path / "probe.tiff")
    writes = disk.count(lambda: TiffPageAppend().write(str(tmp_path / "probe.tiff"), _page(2)))
    append = TiffPageAppend()
    disk.fail(writes, lambda: append.write(str(stack), _page(2)))
    TiffPageAppend().write(str(stack), _page(4))  # another writer's
    append.write(str(stack), _page(2))
    assert _page_values(stack) == [1000, 2000, 5000, 3000]


def test_a_file_that_a_page_cannot_be_appended_to_is_not_tried_again(tmp_path):
    stack = tmp_path / "stack.ome.tiff"
    tifffile.imwrite(stack, _page(0), ome=True)
    before = stack.read_bytes()
    with pytest.raises(JobCannotSucceed, match="Cannot append"):
        TiffPageAppend().write(str(stack), _page(1))
    assert stack.read_bytes() == before


def test_a_multi_page_save_job_run_again_after_a_failure_saves_its_page_once(tmp_path, monkeypatch):
    disk = _FailingDisk(monkeypatch)
    settings = SaveSettings(file_saving_option=FileSavingOption.MULTI_PAGE_TIFF, tiff_compression_level=0)

    def job(i):
        return SaveImageJob(
            capture_info=_info(tmp_path, z=i), capture_image=JobImage(image_array=_page(i)), save_settings=settings
        )

    job(0).run()
    writes = disk.count(lambda: job(1).run())
    third = job(2)
    disk.fail(writes, third.run)  # the page's directory, the last thing written
    assert third.run() is True
    (stack,) = tmp_path.glob("*_stack.tiff")
    assert _page_values(stack) == [1000, 2000, 3000]
    with tifffile.TiffFile(stack) as tif:
        assert [json.loads(page.description)["z_level"] for page in tif.pages] == [0, 1, 2]


# --- OME-TIFF ---------------------------------------------------------------------------------------------


@pytest.fixture
def ome(tmp_path):
    acquisition = AcquisitionInfo(
        total_time_points=2,
        total_z_levels=2,
        total_channels=2,
        channel_names=["channel 0", "channel 1"],
        experiment_path=str(tmp_path),
    )
    planes = [(t, z, c) for t in range(2) for z in range(2) for c in range(2)]

    def job(t, z, c):
        image = np.full((16, 20), 100 * t + 10 * z + c + 1, np.uint16)
        info = _info(tmp_path / str(t), time_point=t, z=z, c=c)
        return SaveOMETiffJob(
            capture_info=info, capture_image=JobImage(image_array=image), acquisition_info=acquisition
        )

    def path():
        folder = ome_tiff_writer.ome_output_folder(acquisition, _info(tmp_path / "0"))
        return os.path.join(folder, ome_tiff_writer.ome_base_name(_info(tmp_path / "0")) + ".ome.tiff")

    def record():
        return ome_tiff_writer.metadata_temp_path(
            acquisition, _info(tmp_path / "0"), ome_tiff_writer.ome_base_name(_info(tmp_path / "0"))
        )

    def expected(done):
        stack = np.zeros((2, 2, 2, 16, 20), np.uint16)
        for t, z, c in done:
            stack[t, z, c] = 100 * t + 10 * z + c + 1
        return stack

    yield type(
        "Ome",
        (),
        dict(
            job=staticmethod(job),
            path=staticmethod(path),
            record=staticmethod(record),
            planes=planes,
            expected=staticmethod(expected),
        ),
    )
    for leftover in (record(), record() + ".lock", record() + ".tmp"):
        if os.path.exists(leftover):
            os.remove(leftover)


def test_an_ome_stack_holds_each_plane_at_its_place(ome):
    for plane in ome.planes:
        assert ome.job(*plane).run() is True
    assert np.array_equal(tifffile.imread(ome.path()).reshape(2, 2, 2, 16, 20), ome.expected(ome.planes))
    assert not os.path.exists(ome.record()), "complete: the record of its planes is no longer needed"


@pytest.mark.parametrize("failing", [0, 3, 7], ids=["first plane", "a middle plane", "last plane"])
def test_an_ome_plane_whose_save_failed_is_saved_again_and_the_others_are_kept(ome, monkeypatch, failing):
    write_plane = ome_tiff_writer.write_plane
    for number, plane in enumerate(ome.planes):
        job = ome.job(*plane)
        if number == failing:
            monkeypatch.setattr(
                ome_tiff_writer, "write_plane", lambda *a, **k: (_ for _ in ()).throw(OSError(28, "No space left"))
            )
            with pytest.raises(OSError):
                job.run()
            monkeypatch.setattr(ome_tiff_writer, "write_plane", write_plane)
        assert job.run() is True
        done = ome.planes[: number + 1]
        if number < 7:
            assert np.array_equal(tifffile.memmap(ome.path(), mode="r").reshape(2, 2, 2, 16, 20), ome.expected(done))
    assert np.array_equal(tifffile.imread(ome.path()).reshape(2, 2, 2, 16, 20), ome.expected(ome.planes))


def test_an_ome_plane_is_saved_again_when_the_record_of_the_planes_could_not_be_written(ome, monkeypatch):
    for plane in ome.planes[:2]:
        ome.job(*plane).run()
    job = ome.job(*ome.planes[2])
    write_metadata = ome_tiff_writer.write_metadata
    replace = os.replace
    monkeypatch.setattr(os, "replace", lambda *a: (_ for _ in ()).throw(OSError(28, "No space left")))
    with pytest.raises(OSError):
        job.run()
    with open(ome.record()) as record:
        assert len(json.load(record)["written_indices"]) == 2, "the record in place is whole, and the old one"
    monkeypatch.setattr(os, "replace", replace)
    assert job.run() is True
    assert np.array_equal(tifffile.memmap(ome.path(), mode="r").reshape(2, 2, 2, 16, 20), ome.expected(ome.planes[:3]))
    assert write_metadata is ome_tiff_writer.write_metadata


@pytest.mark.parametrize("bigtiff", [False, True], ids=["classic", "bigtiff"])
def test_an_ome_stack_whose_final_description_could_not_be_written_gets_it_with_the_job_run_again(
    ome, monkeypatch, bigtiff
):
    """tifffile points the description's tag behind the file's end and then writes the text there. A disk that
    fills in between leaves a tag that leads nowhere: no later attempt could find the description."""
    if bigtiff:
        imwrite = tifffile.imwrite
        monkeypatch.setattr(tifffile, "imwrite", lambda *a, **k: imwrite(*a, **{**k, "bigtiff": True}))
    for plane in ome.planes[:-1]:
        assert ome.job(*plane).run() is True
    with tifffile.TiffFile(ome.path()) as tif:
        assert tif.is_bigtiff == bigtiff
    disk = _FailingDisk(monkeypatch)
    probe_job = ome.job(*ome.planes[-1])
    shutil.copy(ome.path(), ome.path() + ".kept")
    shutil.copy(ome.record(), ome.record() + ".kept")
    writes = disk.count(probe_job.run)
    assert writes >= 2, "the tag, then the text"

    for at in range(1, writes + 1):
        shutil.copy(ome.path() + ".kept", ome.path())
        shutil.copy(ome.record() + ".kept", ome.record())
        job = ome.job(*ome.planes[-1])
        disk.fail(at, job.run)
        with tifffile.TiffFile(ome.path()) as tif:
            assert tif.ome_metadata, f"write {at}: the failed attempt took itself back"
        assert job.run() is True
        with tifffile.TiffFile(ome.path()) as tif:
            assert "channel 1" in tif.ome_metadata, f"write {at}"
        assert np.array_equal(tifffile.imread(ome.path()).reshape(2, 2, 2, 16, 20), ome.expected(ome.planes))
    os.remove(ome.path() + ".kept")
    os.remove(ome.record() + ".kept")


def test_an_ome_stack_whose_record_is_lost_is_not_replaced_by_an_empty_one(ome):
    """The record of the planes written is kept in the temp folder for the whole acquisition. Without it the
    job used to take the stack for a new one: it removed the file and began again, with one plane."""
    for plane in ome.planes[:3]:
        ome.job(*plane).run()
    before = open(ome.path(), "rb").read()
    os.remove(ome.record())  # the temp folder was cleaned
    with pytest.raises(JobCannotSucceed, match="Not replacing it"):
        ome.job(*ome.planes[3]).run()
    assert open(ome.path(), "rb").read() == before


def test_write_plane_refuses_a_file_that_is_not_the_stack_expected(tmp_path):
    path = str(tmp_path / "stack.ome.tiff")
    tifffile.imwrite(path, shape=(2, 1, 1, 16, 20), dtype=np.uint16, metadata={"axes": "TZCYX"}, ome=True)
    plane = np.full((16, 20), 7, np.uint16)
    ome_tiff_writer.write_plane(path, (2, 1, 1, 16, 20), np.uint16, 1, plane)
    assert np.array_equal(tifffile.imread(path).reshape(2, 16, 20)[1], plane)
    assert not tifffile.imread(path).reshape(2, 16, 20)[0].any()
    # What the file reads as does not fit: a read that failed makes it look so, so this is the disk's to
    # sort out (the save is made again), and nothing is written meanwhile.
    before = open(path, "rb").read()
    with pytest.raises(OSError):
        ome_tiff_writer.write_plane(path, (3, 1, 1, 16, 20), np.uint16, 1, plane)
    with pytest.raises(OSError):
        ome_tiff_writer.write_plane(path, (2, 1, 1, 16, 20), np.uint8, 1, plane)
    assert open(path, "rb").read() == before
    with open(path, "r+b") as stack_file:
        stack_file.truncate(tifffile.TiffFile(path).series[0].dataoffset + 16 * 20 * 3)  # half a plane is gone
    size = os.path.getsize(path)
    with pytest.raises((JobCannotSucceed, OSError)):
        ome_tiff_writer.write_plane(path, (2, 1, 1, 16, 20), np.uint16, 1, plane)
    assert os.path.getsize(path) == size, "a file that lost planes is not grown again as if it had them"


# --- Zarr -------------------------------------------------------------------------------------------------


def test_plate_and_well_metadata_that_could_not_be_written_are_written_with_the_job_run_again(tmp_path, monkeypatch):
    """They were written only where the job made its writer, after keeping it: run again, the job found the
    writer and skipped them, and the plate was left without its well metadata."""
    pytest.importorskip("tensorstore")
    import control.core.zarr_writer as zarr_writer

    SaveZarrJob.clear_writers()
    info = ZarrWriterInfo(
        base_path=str(tmp_path),
        t_size=1,
        c_size=1,
        z_size=1,
        is_hcs=True,
        region_fov_counts={"A1": 1},
        pixel_size_um=1.0,
        channel_names=["channel 0"],
        channel_colors=["#FFFFFF"],
        channel_wavelengths=[None],
    )
    image = np.full((32, 32), 7, np.uint16)
    job = SaveZarrJob(
        capture_info=_info(tmp_path / "0"), capture_image=JobImage(image_array=image), zarr_writer_info=info
    )
    write_well_metadata = zarr_writer.write_well_metadata
    try:
        monkeypatch.setattr(
            zarr_writer, "write_well_metadata", lambda *a, **k: (_ for _ in ()).throw(OSError(28, "No space left"))
        )
        with pytest.raises(OSError):
            job.run()
        assert not os.path.exists(os.path.join(info.get_well_path("A1"), "zarr.json"))
        monkeypatch.setattr(zarr_writer, "write_well_metadata", write_well_metadata)
        job.run()
        assert os.path.exists(os.path.join(info.get_well_path("A1"), "zarr.json"))
        assert os.path.exists(os.path.join(info.get_plate_path(), "zarr.json"))
    finally:
        SaveZarrJob.finalize_all_writers()
        SaveZarrJob.clear_writers()
    import tensorstore as ts

    array = ts.open({"driver": "zarr3", "kvstore": {"driver": "file", "path": info.get_output_path("A1", 0)}}).result()
    assert np.array_equal(np.asarray(array[0, 0, 0].read().result()), image)


def test_a_zarr_frame_outside_the_dataset_is_not_tried_again(tmp_path):
    """TensorStore reports a file that it cannot write as a ValueError, so a ValueError is retried. An index that
    is out of range is one too, and no retry will make it fit."""
    pytest.importorskip("tensorstore")
    SaveZarrJob.clear_writers()
    info = ZarrWriterInfo(
        base_path=str(tmp_path),
        t_size=1,
        c_size=1,
        z_size=1,
        is_hcs=True,
        region_fov_counts={"A1": 1},
        pixel_size_um=1.0,
        channel_names=["channel 0"],
        channel_colors=["#FFFFFF"],
        channel_wavelengths=[None],
    )
    job = SaveZarrJob(
        capture_info=_info(tmp_path / "0", z=3),
        capture_image=JobImage(image_array=np.full((32, 32), 7, np.uint16)),
        zarr_writer_info=info,
    )
    try:
        with pytest.raises(JobCannotSucceed, match="outside the dataset"):
            job.run()
    finally:
        SaveZarrJob.finalize_all_writers()
        SaveZarrJob.clear_writers()


def test_a_zarr_dataset_keeps_its_metadata_when_the_disk_is_full_at_the_end(tmp_path, monkeypatch):
    """The completion mark was written into zarr.json itself, which empties the file first."""
    pytest.importorskip("tensorstore")
    from control.core.zarr_writer import ZarrAcquisitionConfig, ZarrWriter

    config = ZarrAcquisitionConfig(
        output_path=str(tmp_path / "data.zarr"), shape=(1, 1, 1, 32, 32), dtype=np.uint16, pixel_size_um=1.0
    )
    writer = ZarrWriter(config)
    writer.initialize()
    writer.write_frame(np.full((32, 32), 7, np.uint16), t=0, c=0, z=0)
    metadata_path = writer._get_metadata_zarr_json_path()
    with open(metadata_path) as metadata_file:
        before = json.load(metadata_file)
    dump = json.dump

    def disk_full(value, file, **kwargs):
        file.write("{")
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(json, "dump", disk_full)
    writer.finalize()
    monkeypatch.setattr(json, "dump", dump)
    with open(metadata_path) as metadata_file:
        assert json.load(metadata_file) == before, "the metadata is whole, without the mark"
    assert not os.path.exists(metadata_path + ".tmp")


def test_a_multi_page_file_that_is_full_is_not_tried_again(tmp_path, monkeypatch):
    """A classic TIFF holds 4 GB. tifffile says so with a ValueError, which would be retried for ever."""
    stack = tmp_path / "stack.tiff"
    for i in range(2):
        TiffPageAppend().write(str(stack), _page(i))
    before = stack.read_bytes()

    def full(self, *args, **kwargs):
        self.filehandle.write(b"part of the page")
        raise ValueError("data too large for non-BigTIFF file")

    monkeypatch.setattr(tifffile.TiffWriter, "write", full)
    with pytest.raises(JobCannotSucceed, match="too large"):
        TiffPageAppend().write(str(stack), _page(2))
    assert stack.read_bytes() == before, "what the attempt wrote is taken back: the two pages are readable"


def test_a_multi_page_file_that_is_full_says_so_where_tifffile_does_not(tmp_path, monkeypatch):
    """Measured with a real file: at 4 GB tifffile raises a struct.error (an offset does not fit 32 bits), whose
    text tells the user nothing. An acquisition that would get there is refused at its start; this is for the
    one that gets there all the same."""
    import struct

    from control.core import job_processing

    stack = tmp_path / "stack.tiff"
    for i in range(2):
        TiffPageAppend().write(str(stack), _page(i))
    before = stack.read_bytes()

    def full(self, *args, **kwargs):
        self.filehandle.write(b"part of the page")
        struct.pack("<I", 2**32)

    monkeypatch.setattr(tifffile.TiffWriter, "write", full)
    with pytest.raises(struct.error):  # the file is far from 4 GB: not that, so not said to be
        TiffPageAppend().write(str(stack), _page(2))
    assert stack.read_bytes() == before

    monkeypatch.setattr(job_processing, "MULTI_PAGE_TIFF_MAX_BYTES", len(before))
    with pytest.raises(JobCannotSucceed, match="has reached the 4 GB"):
        TiffPageAppend().write(str(stack), _page(2))
    assert stack.read_bytes() == before, "what the attempt wrote is taken back: the two pages are readable"


def test_the_size_counted_for_a_multi_page_file_is_not_less_than_the_file(tmp_path):
    """The start check refuses an acquisition by this size. Images that do not compress, with and without
    compression, and the description that an acquisition writes."""
    from control import utils_acquisition
    from control.core.job_processing import multi_page_tiff_file_bytes

    image = np.random.default_rng(0).integers(0, 2**16, size=(512, 640), dtype=np.uint16)
    description = json.dumps(
        {"z_level": 12, "channel": "Fluorescence 405 nm Ex", "region_id": "A1", "fov": 3}
        | {key: 12.345678 for key in ("x_mm", "y_mm", "z_mm", "z_piezo (um)")}
        | {"time": "2026-12-30 12:00:00.000000", "channel_index": 3}
    )
    for level in (0, 1, 9):
        stack = tmp_path / f"stack_{level}.tiff"
        for _ in range(5):
            TiffPageAppend().write(
                str(stack),
                image,
                metadata=json.loads(description),
                description=description,
                extratags=[(285, "s", 0, "Fluorescence 405 nm Ex", False)],
                **utils_acquisition.tiff_compression_kwargs(level),
            )
        assert image.nbytes * 5 <= stack.stat().st_size <= multi_page_tiff_file_bytes(5, image.nbytes)
