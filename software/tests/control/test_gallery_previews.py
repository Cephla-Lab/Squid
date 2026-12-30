"""Colour composite previews of an acquisition: from the mosaic overview, or from the first field of view."""

import os
import shutil

import cv2
import numpy as np
import pytest
import tifffile

from control.gallery_previews import (
    PREVIEW_MAX_SIDE,
    array_to_pixmap,
    channel_rgb,
    composite,
    find_preview_source,
    load_channel_planes,
    load_preview_planes,
    load_thumbnail_array,
    stretch_to_unit,
    write_preview_png,
)
from tests.control.gallery_fixtures import saving_root, write_acquisition  # noqa: F401  (saving_root is a fixture)

BF = "BF LED matrix full"
F488 = "Fluorescence 488 nm Ex"
F638 = "Fluorescence 638 nm Ex"


def test_channel_rgb_uses_the_channel_colour_map():
    assert channel_rgb(F488) == (0x1F, 0xFF, 0x00)
    assert channel_rgb(BF) == (255, 255, 255)


def test_find_preview_source_prefers_the_latest_overview(saving_root):
    folder = write_acquisition(saving_root, "exp", nt=2, with_overview=True)
    src = find_preview_source(str(folder))
    assert src.kind == "overview"
    assert src.overview_path.endswith(os.path.join("1", "mosaic_view", "mosaic_plate_5um.ome.tiff"))
    assert src.channels == [BF, F488]  # from the sidecar yaml


def test_find_preview_source_reads_channel_names_from_the_ome_metadata_then_numbers_them(saving_root):
    folder = write_acquisition(saving_root, "exp", nt=1, with_overview=True)
    mosaic = folder / "0" / "mosaic_view"
    os.remove(mosaic / "mosaic_plate_5um.yaml")
    stack = np.zeros((2, 10, 10), np.uint16)
    tifffile.imwrite(
        mosaic / "mosaic_plate_5um.ome.tiff", stack, metadata={"axes": "CYX", "Channel": {"Name": ["a", "b"]}}
    )
    assert find_preview_source(str(folder)).channels == ["a", "b"]
    tifffile.imwrite(mosaic / "mosaic_plate_5um.ome.tiff", stack, ome=False)
    assert find_preview_source(str(folder)).channels == ["channel 1", "channel 2"]


def test_find_preview_source_falls_back_to_first_fov_images(saving_root):
    folder = write_acquisition(saving_root, "exp", nt=2)
    src = find_preview_source(str(folder))
    assert src.kind == "images" and set(src.image_paths) == {BF, F488}
    assert all(os.path.basename(p).startswith("A1_0_0_") for p in src.image_paths.values())
    assert sorted(src.channels) == sorted([BF, F488])


def test_find_preview_source_reads_the_first_fov_of_a_multipage_stack(saving_root, tmp_path):
    folder = write_acquisition(saving_root, "exp", images="multipage", nz=3)
    src = find_preview_source(str(folder))
    assert src.kind == "stack" and src.channels == [BF, F488]
    assert os.path.basename(src.stack_path) == "A1_0_stack.tiff"

    planes = load_channel_planes(src, PREVIEW_MAX_SIDE)
    assert list(planes) == [BF, F488]
    assert all(plane.shape == (48, 64) and plane.any() for plane in planes.values())  # z=0, not the black z>0
    assert write_preview_png(str(folder), str(tmp_path / "p.png")) == [BF, F488]


def test_find_preview_source_reads_t0_z0_of_an_ome_tiff(saving_root, tmp_path):
    folder = write_acquisition(saving_root, "exp", images="ome", nz=3, nt=2)
    src = find_preview_source(str(folder))
    assert src.kind == "ome" and src.channels == [BF, F488]
    assert src.ome_path.endswith(os.path.join("ome_tiff", "A1_0.ome.tiff"))

    planes = load_channel_planes(src, PREVIEW_MAX_SIDE)
    assert list(planes) == [BF, F488]
    assert all(plane.shape == (48, 64) and plane.any() for plane in planes.values())  # only t=0, z=0 is lit
    assert write_preview_png(str(folder), str(tmp_path / "p.png")) == [BF, F488]


def test_find_preview_source_finds_an_ome_tiff_inside_the_first_timepoint(saving_root):
    folder = write_acquisition(saving_root, "exp", images="ome", nz=1, nt=1)
    os.makedirs(folder / "0" / "ome_tiff")
    os.replace(folder / "ome_tiff" / "B2_0.ome.tiff", folder / "0" / "ome_tiff" / "B2_0.ome.tiff")
    shutil.rmtree(folder / "ome_tiff")
    src = find_preview_source(str(folder))
    assert src.kind == "ome" and src.ome_path.endswith(os.path.join("0", "ome_tiff", "B2_0.ome.tiff"))
    assert list(load_channel_planes(src, PREVIEW_MAX_SIDE)) == [BF, F488]


def test_find_preview_source_none_for_zarr_without_overview(saving_root):
    folder = write_acquisition(saving_root, "exp", images="zarr")
    src = find_preview_source(str(folder))
    assert src.kind == "none" and src.image_paths == {} and src.channels == []


def test_composite_colours_channels_and_clips():
    # Both channels span their range, so the stretch maps 0 -> 0 and 4000 -> 1 (a flat channel would map by dtype range instead).
    planes = {F488: np.array([[0, 4000]], np.uint16), F638: np.array([[4000, 0]], np.uint16)}
    rgb = composite(planes)
    assert rgb.shape == (1, 2, 3)
    assert rgb[0, 0].tolist() == [255, 0, 0]  # 638 only
    assert rgb[0, 1].tolist() == [0x1F, 0xFF, 0x00]  # 488 only, its map colour
    assert composite(planes, visible={F488})[0, 0].tolist() == [0, 0, 0]
    both = composite({F488: np.array([[0, 4000]], np.uint16), F638: np.array([[0, 4000]], np.uint16)})
    assert both[0, 1].tolist() == [255, 255, 0]  # additive, clipped


def test_composite_keeps_a_flat_channel_dark_and_handles_rgb_planes():
    flat = composite({F488: np.zeros((4, 4), np.uint16)})
    assert flat.max() == 0
    assert stretch_to_unit(np.full((2, 2), 32768, np.uint16)).max() == np.float32(32768 / 65535)
    assert composite({}).shape == (1, 1, 3) and composite({}).max() == 0
    colour = np.zeros((4, 4, 3), np.uint8)
    colour[..., 0] = 255
    assert composite({BF: colour}).shape == (4, 4, 3)


def test_write_preview_png_writes_a_bounded_rgb_png(saving_root, tmp_path):
    folder = write_acquisition(saving_root, "exp", nt=1, with_overview=True)
    mosaic = folder / "0" / "mosaic_view" / "mosaic_plate_5um.ome.tiff"
    stack = np.zeros((2, 400, 600), np.uint16)
    stack[0, :200] = 4000
    stack[1, 200:] = 4000
    tifffile.imwrite(mosaic, stack, metadata={"axes": "CYX"})
    out = str(tmp_path / "preview.png")

    channels = write_preview_png(str(folder), out)

    assert channels == [BF, F488]
    bgr = cv2.imread(out, cv2.IMREAD_UNCHANGED)
    assert bgr.shape == (341, 512, 3)
    assert bgr[0, 0, ::-1].tolist() == [255, 255, 255]  # BF lights the top half
    assert bgr[-1, 0, ::-1].tolist() == [0x1F, 0xFF, 0x00]  # 488 lights the bottom half


def test_write_preview_png_replaces_the_file_whole(saving_root, tmp_path, monkeypatch):
    """A preview being upgraded is never seen half-written: it is written beside, then moved over the old one."""
    folder = write_acquisition(saving_root, "exp", nt=1, with_overview=True)
    out = tmp_path / "preview.png"
    out.write_bytes(b"old preview")
    moves = []
    real_replace = os.replace

    def replace(src, dst):
        moves.append((str(src), str(dst), out.read_bytes()))
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", replace)

    assert write_preview_png(str(folder), str(out)) is not None

    assert moves == [(str(out) + ".tmp", str(out), b"old preview")]  # the old file is intact until the move
    assert cv2.imread(str(out)) is not None
    assert not os.path.exists(str(out) + ".tmp")


def test_write_preview_png_returns_none_without_a_source(saving_root, tmp_path):
    folder = write_acquisition(saving_root, "exp", images="zarr")
    out = str(tmp_path / "preview.png")
    assert write_preview_png(str(folder), out) is None
    assert not os.path.exists(out)


def test_write_preview_png_survives_an_unreadable_image(saving_root, tmp_path):
    folder = write_acquisition(saving_root, "exp", nt=1)
    junk = folder / "0" / "A1_0_0_Fluorescence_488_nm_Ex.tiff"
    junk.write_bytes(b"not a tiff")
    out = str(tmp_path / "preview.png")

    channels = write_preview_png(str(folder), out)

    assert channels is not None and os.path.exists(out)
    bgr = cv2.imread(out)
    assert bgr is not None and bgr[..., 1].max() > 0  # BF (white) still drawn


def test_load_channel_planes_downsamples_but_never_upsamples(saving_root):
    folder = write_acquisition(saving_root, "exp", nt=1, with_overview=True)
    src = find_preview_source(str(folder))
    small = load_channel_planes(src, 30)
    assert small[BF].shape == (20, 30) and small[BF].dtype == np.uint16
    big = load_channel_planes(src, 512)
    assert big[BF].shape == (40, 60)


def test_load_thumbnail_array_stretches_16bit_and_fits_the_size(tmp_path):
    image = np.full((400, 800), 1000, dtype=np.uint16)
    image[:, 400:] = 1200  # a dim image: 200 counts of contrast out of 65535
    path = tmp_path / "dim.tiff"
    tifffile.imwrite(path, image)

    thumb = load_thumbnail_array(str(path), 100)

    assert thumb.dtype == np.uint8
    assert thumb.shape == (50, 100)
    assert thumb[:, :45].max() < 10 and thumb[:, 55:].min() > 245


def test_load_thumbnail_array_max_projects_a_small_overview(tmp_path):
    stack = np.zeros((2, 40, 60), dtype=np.uint16)
    stack[0, :20, 10:50] = 4000  # channel 0 lights the top of a well, channel 1 the bottom
    stack[1, 20:, 10:50] = 4000
    path = tmp_path / "mosaic_plate_5um.ome.tiff"
    tifffile.imwrite(path, stack, metadata={"axes": "CYX"})

    thumb = load_thumbnail_array(str(path), 60)

    assert thumb.shape == (40, 60)
    assert thumb[:, 10:50].min() > 200  # both halves lit: the channels were combined
    assert thumb[:, :10].max() < 10 and thumb[:, 50:].max() < 10


def test_load_thumbnail_array_keeps_a_flat_image_at_its_own_level(tmp_path):
    """No contrast to stretch: an empty frame stays black, a lit one shows grey instead of black."""
    tifffile.imwrite(tmp_path / "dark.tiff", np.zeros((20, 20), dtype=np.uint16))
    tifffile.imwrite(tmp_path / "lit.tiff", np.full((20, 20), 32768, dtype=np.uint16))

    assert load_thumbnail_array(str(tmp_path / "dark.tiff"), 100).max() == 0
    lit = load_thumbnail_array(str(tmp_path / "lit.tiff"), 100)
    assert 120 <= lit.min() <= lit.max() <= 135


def test_load_thumbnail_array_reads_color_images_and_rejects_junk(tmp_path):
    import cv2

    color = np.zeros((30, 40, 3), dtype=np.uint8)
    color[..., 2] = 255  # BGR red
    cv2.imwrite(str(tmp_path / "c.png"), color)
    (tmp_path / "junk.tiff").write_bytes(b"not a tiff")

    thumb = load_thumbnail_array(str(tmp_path / "c.png"), 40)
    assert thumb.shape == (30, 40, 3)
    assert thumb[0, 0].tolist() == [255, 0, 0]  # RGB
    assert load_thumbnail_array(str(tmp_path / "junk.tiff"), 100) is None
    assert load_thumbnail_array(str(tmp_path / "missing.tiff"), 100) is None


def test_array_to_pixmap(qtbot):
    gray = array_to_pixmap(np.zeros((20, 30), dtype=np.uint8))
    rgb = array_to_pixmap(np.zeros((20, 30, 3), dtype=np.uint8))
    assert (gray.width(), gray.height()) == (30, 20)
    assert (rgb.width(), rgb.height()) == (30, 20)


@pytest.mark.parametrize("with_yaml", [True, False])
def test_first_fov_images_accept_underscores_in_the_region_name(saving_root, with_yaml):
    """Flexible scans take ids such as sample_left; the two numbers, not the first underscore, split the name."""
    folder = write_acquisition(
        saving_root, "flex", widget_type="flexible", regions=(("sample_left", 2),), with_yaml=with_yaml
    )
    src = find_preview_source(str(folder))
    assert src.kind == "images" and sorted(src.channels) == sorted([BF, F488])
    assert all(os.path.basename(p).startswith("sample_left_0_0_") for p in src.image_paths.values())


def test_a_channel_name_starting_with_digits_is_told_apart_by_the_run_s_channel_list(saving_root):
    folder = write_acquisition(saving_root, "digits", channels=("488 nm", BF))
    src = find_preview_source(str(folder))
    assert sorted(src.channels) == ["488 nm", BF]
    assert os.path.basename(src.image_paths["488 nm"]) == "A1_0_0_488_nm.tiff"
    assert os.path.basename(src.image_paths[BF]) == "A1_0_0_BF_LED_matrix_full.tiff"


def test_channel_names_fall_back_to_the_older_acquisition_channels_file(saving_root):
    folder = write_acquisition(saving_root, "older", channels=("488 nm", BF), with_yaml=False)
    with open(folder / "acquisition_channels.yaml", "w", encoding="utf-8") as f:
        f.write("channels:\n  - name: 488 nm\n  - name: BF LED matrix full\nobjective: 20x\n")
    src = find_preview_source(str(folder))
    assert sorted(src.channels) == ["488 nm", BF]
    assert os.path.basename(src.image_paths["488 nm"]) == "A1_0_0_488_nm.tiff"


def test_an_overview_that_does_not_open_gives_way_to_an_earlier_one_and_then_to_the_images(saving_root, tmp_path):
    """A mosaic save that failed part-way leaves a file the previews cannot open: the preview comes from the previous
    timepoint's overview, or from the first images."""
    folder = write_acquisition(saving_root, "exp", nt=2, with_overview=True)
    (folder / "1" / "mosaic_view" / "mosaic_plate_5um.ome.tiff").write_bytes(b"not a tiff")
    src = find_preview_source(str(folder))
    assert src.kind == "overview"
    assert src.overview_path.endswith(os.path.join("0", "mosaic_view", "mosaic_plate_5um.ome.tiff"))
    (folder / "0" / "mosaic_view" / "mosaic_plate_5um.ome.tiff").write_bytes(b"not a tiff")
    assert find_preview_source(str(folder)).kind == "images"
    assert set(write_preview_png(str(folder), str(tmp_path / "preview.png"))) == {BF, F488}


def test_an_overview_whose_pages_do_not_decode_gives_way_to_the_next_source(saving_root, tmp_path):
    """The file opens (its header is intact) but its image data is damaged, so no plane decodes: the PNG and the
    details pane fall back to the first images instead of showing nothing."""
    folder = write_acquisition(saving_root, "exp", nt=1, with_overview=True)
    overview = folder / "0" / "mosaic_view" / "mosaic_plate_5um.ome.tiff"
    stack = np.random.default_rng(1).integers(0, 4000, (2, 40, 60), dtype=np.uint16)
    tifffile.imwrite(overview, stack, metadata={"axes": "CYX"}, compression="zlib")
    damaged = bytearray(overview.read_bytes())
    with tifffile.TiffFile(overview) as tif:
        for page in tif.pages:
            for offset, count in zip(page.dataoffsets, page.databytecounts):
                damaged[offset : offset + count] = b"\xff" * count
    overview.write_bytes(bytes(damaged))

    assert find_preview_source(str(folder)).kind == "overview"  # its header still reads
    source, planes = load_preview_planes(str(folder), PREVIEW_MAX_SIDE)
    assert source.kind == "images" and set(planes) == {BF, F488}
    assert set(write_preview_png(str(folder), str(tmp_path / "preview.png"))) == {BF, F488}


def test_a_large_uncompressed_overview_is_sampled_through_a_memory_map(tmp_path, monkeypatch):
    """A plate-wide overview is never loaded whole: a page that can be memory-mapped is sampled from the file; a
    compressed one is still read in full, and both give the same picture."""
    import control.gallery_previews as previews

    reads = []
    real_asarray = tifffile.TiffPage.asarray

    def spying_asarray(self, *args, **kwargs):
        reads.append(kwargs.get("out"))
        return real_asarray(self, *args, **kwargs)

    monkeypatch.setattr(tifffile.TiffPage, "asarray", spying_asarray)
    ramp = (np.arange(1100) * 54).astype(np.uint16)
    stack = np.stack([np.tile(ramp, (1100, 1)), np.tile(ramp[:, None], (1, 1100))])  # (2, 1100, 1100)
    plain = tmp_path / "mosaic_plate_2um.ome.tiff"
    tifffile.imwrite(plain, stack, metadata={"axes": "CYX"})
    source = previews.PreviewSource("overview", overview_path=str(plain), channels=["a", "b"])

    planes = load_channel_planes(source, 256)

    assert reads == ["memmap", "memmap"]
    assert planes["a"].shape == (256, 256) and planes["a"].dtype == np.uint16
    reference = previews._to_plane(stack[0], 256)
    assert np.abs(planes["a"].astype(int) - reference.astype(int)).max() < 300  # sampled, then area-averaged

    reads.clear()
    compressed = tmp_path / "mosaic_plate_2um_zlib.ome.tiff"
    tifffile.imwrite(compressed, stack, metadata={"axes": "CYX"}, compression="zlib")
    source = previews.PreviewSource("overview", overview_path=str(compressed), channels=["a", "b"])
    planes = load_channel_planes(source, 256)
    assert reads == [None, None]
    assert np.array_equal(planes["b"], previews._to_plane(stack[1], 256))


def _write_record(history_dir, folder, wells=True, copy_to_folder=False):
    """The mosaic record of an acquisition of two wells (or of two places that are not wells), two channels."""
    from control.core.mosaic_record import MosaicRecorder, RecordTile, RunInfo
    from squid.acquisition_history import entry_id_for

    recorder = MosaicRecorder(history_dir)
    recorder.begin(
        RunInfo(
            entry_id=entry_id_for(str(folder)), folder=str(folder) if copy_to_folder else None, target_pixel_size_um=2.0
        )
    )
    if wells:
        recorder.set_meta(
            plate=dict(
                num_rows=2, num_cols=3, well_slot_shape=[0, 0], fov_grid_shape=[1, 1], well_ids=["A1", "B3"],
                well_slot_size_mm=[0.4, 0.4], well_origins_mm={"A1": [10.0, 10.0], "B3": [28.0, 19.0]},
            )  # fmt: skip
        )
    for fov, (well, row, col, x0, y0) in enumerate((("A1", 0, 0, 10.0, 10.0), ("B3", 1, 2, 28.0, 19.0))):
        for channel, value in ((BF, 1000), (F488, 3000)):
            image = np.full((200, 200), value * (fov + 1), np.uint16)
            recorder.add(
                RecordTile(
                    time_point=0, region=well, fov=0, channel=channel, x_mm=x0 + 0.2, y_mm=y0 + 0.2, pixel_size_um=2.0,
                    image=image, well_row=row, well_col=col, well_origin_mm=(x0, y0) if wells else None,
                )  # fmt: skip
            )
    recorder.end_time_point(0)
    recorder.end()
    recorder.stop()


def test_the_preview_comes_from_the_mosaic_record_with_or_without_the_folder(saving_root, tmp_path, monkeypatch):
    """The record on this computer is the first source, also over a saved overview, and it is there when the
    acquisition's folder is not."""
    monkeypatch.setenv("SQUID_ACQUISITION_HISTORY_DIR", str(tmp_path / "history"))
    folder = write_acquisition(saving_root, "exp", nt=1, with_overview=True)
    _write_record(tmp_path / "history", folder)

    source, planes = load_preview_planes(str(folder), 256)
    assert source.kind == "record" and source.channels == [BF, F488] and source.record_time_point == 0
    # The plate, each well in its slot: 2 rows and 3 columns of slots, so three wide for two high.
    assert set(planes) == {BF, F488} and planes[BF].shape == planes[F488].shape
    height, width = planes[BF].shape
    assert width == 256 and height == pytest.approx(256 * 2 / 3, abs=4)
    slot_h, slot_w = height // 2, width // 3
    assert (
        planes[BF][slot_h // 2, slot_w // 2] == 1000
        and planes[BF][slot_h + slot_h // 2, 2 * slot_w + slot_w // 2] == 2000
    )
    assert planes[F488][slot_h // 2, slot_w // 2] == 3000 and planes[BF][slot_h // 2, slot_w + slot_w // 2] == 0
    assert write_preview_png(str(folder), str(tmp_path / "p.png")) == [BF, F488]
    assert cv2.imread(str(tmp_path / "p.png")).shape[1] == 256 * 2

    shutil.rmtree(folder)
    source, planes = load_preview_planes(str(folder), 256)
    assert source.kind == "record" and set(planes) == {BF, F488}


def test_a_record_of_places_that_are_not_wells_is_drawn_where_they_are_on_the_stage(tmp_path, monkeypatch):
    monkeypatch.setenv("SQUID_ACQUISITION_HISTORY_DIR", str(tmp_path / "history"))
    folder = tmp_path / "data" / "run"
    _write_record(tmp_path / "history", folder, wells=False)
    planes = load_preview_planes(str(folder), 256)[1]
    height, width = planes[BF].shape
    # 18.4 mm across and 9.4 mm down: the two tiles are in opposite corners.
    assert width == 256 and height == pytest.approx(256 * 9.4 / 18.4, abs=3)
    assert planes[BF][1, 1] == 1000 and planes[BF][-2, -2] == 2000 and planes[BF][height // 2, width // 2] == 0


def test_on_another_computer_the_preview_comes_from_the_copy_in_the_folder(tmp_path, monkeypatch):
    from control.gallery_import import inspect_images

    monkeypatch.setenv("SQUID_ACQUISITION_HISTORY_DIR", str(tmp_path / "history"))
    folder = tmp_path / "data" / "run"
    (folder / "0").mkdir(parents=True)
    _write_record(tmp_path / "history", folder, copy_to_folder=True)
    shutil.rmtree(tmp_path / "history")  # this computer never saw the acquisition
    source = find_preview_source(str(folder))
    assert source.kind == "record" and source.record_path == str(folder / "0" / "mosaic_view" / "mosaic_record.sqlite")
    assert set(load_channel_planes(source, 128)) == {BF, F488}
    # ... and "Add folder to history" draws its thumbnail from it.
    _, thumbnail_source = inspect_images(str(folder))
    assert thumbnail_source == source.record_path
    thumbnail = load_thumbnail_array(thumbnail_source, 96)
    assert thumbnail is not None and max(thumbnail.shape[:2]) == 96 and thumbnail.max() > 0
