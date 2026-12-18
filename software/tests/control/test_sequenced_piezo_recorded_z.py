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


def test_the_error_of_a_fine_step_adds_up_over_the_stack():
    """0.1 um is 21.8 counts: 21 are stepped, and the 100th plane is 0.38 um below where the request puts it."""
    top = piezo_plan().piezo_plane_z_um(0.0, 99, 0.1)

    assert top == pytest.approx(99 * 21 * 300 / 65535)
    assert 9.9 - top == pytest.approx(0.383, abs=0.001)


@pytest.mark.parametrize("axis", [StackAxisType.NONE, StackAxisType.STEPPER])
def test_a_burst_that_does_not_drive_the_piezo_leaves_it_where_it_was(axis):
    plan = StackPlan.__new__(StackPlan)  # a stepper plan needs its axis; nothing of that is asked for here
    object.__setattr__(plan, "axis", axis)

    assert plan.piezo_plane_z_um(20.0, 0, REQUESTED_UM) == 20.0


def test_piezo_planes_and_the_coordinates_table_step_by_the_truncated_dz(sequencing_setup, monkeypatch):  # noqa: F811
    tracker, status, _ = run_acquisition(FLUORESCENCE, sequenced=True, monkeypatch=monkeypatch, dz_um=REQUESTED_UM)

    assert status.frames_fired == NZ * len(FLUORESCENCE)  # it was sequenced
    z_um = [info.z_piezo_um for info in tracker.infos if info.configuration.name == FLUORESCENCE[0]]
    assert np.diff(z_um) == pytest.approx([TRUNCATED_UM] * (NZ - 1))
    assert np.diff(coordinates_table(tracker)["z_piezo (um)"]) == pytest.approx([TRUNCATED_UM] * (NZ - 1))


def test_the_ome_z_spacing_of_a_piezo_stack_is_the_truncated_step(sequencing_setup, monkeypatch):  # noqa: F811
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
        on_controller=new_experiment_with_the_requested_step,
    )

    assert status.frames_fired == NZ * len(FLUORESCENCE)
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
