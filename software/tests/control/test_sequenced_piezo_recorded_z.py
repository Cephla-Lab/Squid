"""A piezo stack is recorded where the controller puts it, as a stepper stack is.

The program carries the layer step in whole DAC counts, truncated (piezo_step_lsb), and the controller repeats that
one step per layer. The z recorded with every frame, the coordinates table and the z spacing of the saved files
follow the step it takes; the requested one stays in "acquisition parameters.json".
"""

import json
import os
import xml.etree.ElementTree as ET

import numpy as np
import pytest

import control._def
from control.core.sequenced_acquisition import StackPlan
from control.sequencer_program import StackAxisType
from tests.control.test_sequenced_acquisition_e2e import (  # noqa: F401 (sequencing_setup is a fixture)
    FLUORESCENCE,
    NZ,
    coordinates_table,
    run_acquisition,
    sequencing_setup,
)

# 1.4 um on the 300 um piezo is 305.83 DAC counts (300 um / 65535 = 4.58 nm each): the controller steps 305.
REQUESTED_UM = 1.4
TRUNCATED_UM = 305 * 300 / 65535  # 1.3962 um


def piezo_plan(flip=False) -> StackPlan:
    return StackPlan(StackAxisType.PIEZO, 300, flip)


def test_a_piezo_step_that_does_not_divide_into_dac_counts_is_truncated():
    assert piezo_plan().piezo_step_um(REQUESTED_UM) == pytest.approx(TRUNCATED_UM)
    assert piezo_plan().piezo_step_um(-REQUESTED_UM) == pytest.approx(TRUNCATED_UM)  # a spacing, whatever the direction
    assert piezo_plan(flip=True).piezo_step_um(REQUESTED_UM) == pytest.approx(TRUNCATED_UM)  # or the DAC's


def test_a_piezo_plane_is_whole_dac_counts_from_where_the_stack_started():
    planes = [piezo_plan().piezo_plane_z_um(20.0, layer, REQUESTED_UM) for layer in range(3)]

    assert planes == pytest.approx([20.0, 20.0 + TRUNCATED_UM, 20.0 + 2 * TRUNCATED_UM])
    assert piezo_plan(flip=True).piezo_plane_z_um(20.0, 2, REQUESTED_UM) == pytest.approx(planes[2])  # um, not DAC
    assert piezo_plan().piezo_plane_z_um(20.0, 2, -REQUESTED_UM) == pytest.approx(20.0 - 2 * TRUNCATED_UM)  # FROM TOP
    # The truncation adds up: 0.1 um is 21.8 counts, 21 are stepped, and the 100th plane is 0.38 um short of 9.9 um.
    assert piezo_plan().piezo_plane_z_um(0.0, 99, 0.1) == pytest.approx(9.9 - 0.383, abs=0.001)


def test_a_flat_program_records_the_piezo_where_it_is_also_without_a_piezo_range():
    """A one-plane acquisition started without the piezo has a plan without a piezo range, and the piezo can be
    switched on while it runs (set_use_piezo reaches the running worker). Its frames are then recorded with the
    piezo where it is: the program does not move it."""
    flat = StackPlan.for_acquisition(nz=1, stack_axis=None, piezo_range_um=None, piezo_flip=False)

    assert flat.piezo_plane_z_um(20.0, 0, REQUESTED_UM) == 20.0
    assert flat.piezo_step_um(REQUESTED_UM) == 0.0


def test_a_piezo_stack_is_recorded_at_the_truncated_step(sequencing_setup, monkeypatch):  # noqa: F811
    """In each frame's z, in the coordinates table and in the saved files' z spacing; the request stays in the
    parameters file. One run, as the stepper's two (planes and table; OME spacing) between them."""
    import tifffile

    monkeypatch.setattr(control._def, "FILE_SAVING_OPTION", control._def.FileSavingOption.OME_TIFF)

    def new_experiment_with_the_requested_step(mpc):
        # As the GUI does: the step is set before the experiment starts (the stub starts one when it is built).
        mpc.set_deltaZ(REQUESTED_UM)
        mpc.start_new_experiment("piezo z spacing")

    tracker, status, _ = run_acquisition(
        FLUORESCENCE,
        sequenced=True,
        monkeypatch=monkeypatch,
        dz_um=REQUESTED_UM,
        binning=(4, 4),
        on_controller=new_experiment_with_the_requested_step,
    )

    assert status.frames_fired == NZ * len(FLUORESCENCE)  # it was sequenced
    z_um = [info.z_piezo_um for info in tracker.infos if info.configuration.name == FLUORESCENCE[0]]
    assert np.diff(z_um) == pytest.approx([TRUNCATED_UM] * (NZ - 1))
    assert np.diff(coordinates_table(tracker)["z_piezo (um)"]) == pytest.approx([TRUNCATED_UM] * (NZ - 1))
    ome_files = [name for name in tracker.files if name.endswith(".ome.tiff")]
    assert ome_files
    for name in ome_files:
        with tifffile.TiffFile(os.path.join(tracker.root, name)) as tif:
            pixels = ET.fromstring(tif.ome_metadata).find(
                "ome:Image/ome:Pixels", {"ome": "http://www.openmicroscopy.org/Schemas/OME/2016-06"}
            )
        assert float(pixels.get("PhysicalSizeZ")) == pytest.approx(TRUNCATED_UM)
    with open(os.path.join(tracker.root, "acquisition parameters.json")) as f:
        assert json.load(f)["dz(um)"] == pytest.approx(REQUESTED_UM)
