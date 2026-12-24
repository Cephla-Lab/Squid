"""Qt-free application of saved acquisition settings to the MultiPointController and ScanCoordinates.

One function for every programmatic caller — the TCP/MCP `run_acquisition_from_yaml` command and the
fluidics protocol runner's imaging steps — so they all set the same fields the Wellplate tab's Start
button sets (z range, focus map, skip saving, widget type, scan size/overlap, xy mode, piezo, AF) and
rebuild Load-Coordinates regions from explicit FOV lists. Widgets read their own controls instead.
"""

import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

import control._def
import control.utils
from control.acquisition_yaml_loader import (
    AcquisitionYAMLData,
    parse_laser_af_per_stack,
    parse_range,
    parse_z_stack_order,
)
from control.utils import serialize_for_yaml


@dataclass(frozen=True)
class AppliedSettings:
    regions: int
    fovs: int
    channels: List[str]
    nz: int


def parse_wells(wells: str, wellplate_format: str) -> Dict[str, Tuple[float, float]]:
    """'A1:B3' (range) or 'A1,A2,B1' (list) -> {well_id: (x_mm, y_mm)} for the named plate format.

    Resolves through plate_transform_for(wellplate_format), so WELLPLATE_OFFSET (and any measured
    placement) is applied exactly as at every other well->stage site. An unknown format raises via
    get_wellplate_settings instead of silently falling back to invented geometry. Descriptors that do
    not look like a well are skipped (the TCP command's historical behaviour).
    """
    from control.core.plate_transform import plate_transform_for

    def index_to_row(index: int) -> str:
        index += 1
        row = ""
        while index > 0:
            index -= 1
            row = chr(index % 26 + ord("A")) + row
            index //= 26
        return row

    transform = plate_transform_for(wellplate_format)

    well_coords: Dict[str, Tuple[float, float]] = {}
    pattern = r"([A-Za-z]+)(\d+):?([A-Za-z]*)(\d*)"

    for desc in wells.split(","):
        match = re.match(pattern, desc.strip())
        if not match:
            continue

        start_row, start_col, end_row, end_col = match.groups()
        start_row_idx = control.utils.row_to_index(start_row)
        start_col_idx = int(start_col) - 1

        if end_row and end_col:
            # Range like A1:B3
            end_row_idx = control.utils.row_to_index(end_row)
            end_col_idx = int(end_col) - 1
            for row_idx in range(start_row_idx, end_row_idx + 1):
                for col_idx in range(start_col_idx, end_col_idx + 1):
                    well_id = index_to_row(row_idx) + str(col_idx + 1)
                    well_coords[well_id] = transform.well_center_mm(row_idx, col_idx)
        else:
            # Single well like A1
            well_id = start_row.upper() + start_col
            well_coords[well_id] = transform.well_center_mm(start_row_idx, start_col_idx)

    return well_coords


def _validate_channels(microscope, channel_names: List[str]) -> None:
    current_objective = microscope.objective_store.current_objective
    available = microscope.config_repo.get_merged_channels(current_objective)
    available_names = [ch.name for ch in available] if available else []
    invalid = [ch for ch in channel_names if ch not in available_names]
    if invalid:
        raise ValueError(f"Invalid channels: {invalid}. Available: {available_names}")


def _z_from_center(center, default_z: float) -> float:
    return float(center[2]) if center is not None and len(center) > 2 else default_z


def _configure_regions(scan_coordinates, microscope, data: AcquisitionYAMLData, wells: Optional[str]) -> None:
    scan_coordinates.clear_regions()
    current_z = microscope.stage.get_pos().z_mm
    scan_size_mm = data.scan_size_mm or 2.0
    scan_shape = data.scan_shape or "Square"
    regions = data.wellplate_regions if data.widget_type == "wellplate" else data.flexible_positions

    if wells:
        well_coords = parse_wells(wells, data.wellplate_format or "96 well plate")
        if not well_coords:
            raise ValueError(f"Could not parse wells: {wells}")
        for well_id, (well_x, well_y) in well_coords.items():
            scan_coordinates.add_region(
                well_id=well_id,
                center_x=well_x,
                center_y=well_y,
                scan_size_mm=scan_size_mm,
                overlap_percent=data.overlap_percent,
                shape=scan_shape,
            )
            if well_id in scan_coordinates.region_centers:
                scan_coordinates.region_centers[well_id][2] = current_z
    elif regions:
        for region in regions:
            name = region.get("name", "region")
            center = region.get("center_mm")
            fovs = region.get("fovs")
            if fovs:
                scan_coordinates.add_region_from_fovs(name, fovs, shape=region.get("shape") or "Manual")
            elif data.widget_type == "wellplate":
                if center is None:
                    raise ValueError(f"Region {name} has neither fovs nor center_mm")
                scan_coordinates.add_region(
                    well_id=name,
                    center_x=center[0],
                    center_y=center[1],
                    scan_size_mm=scan_size_mm,
                    overlap_percent=data.overlap_percent,
                    shape=region.get("shape", scan_shape),
                )
                if name in scan_coordinates.region_centers:
                    scan_coordinates.region_centers[name][2] = _z_from_center(center, current_z)
            else:
                if center is None:
                    raise ValueError(f"Position {name} has neither fovs nor center_mm")
                scan_coordinates.add_flexible_region(
                    region_id=name,
                    center_x=center[0],
                    center_y=center[1],
                    center_z=_z_from_center(center, current_z),
                    Nx=data.nx,
                    Ny=data.ny,
                    overlap_percent=data.overlap_percent,
                )
    else:
        raise ValueError("No wells or regions specified in YAML and no wells override provided")

    scan_coordinates.sort_coordinates()


def apply_acquisition_settings(
    controller, scan_coordinates, microscope, data: AcquisitionYAMLData, wells: Optional[str] = None
) -> AppliedSettings:
    """Configure `controller` and `scan_coordinates` from `data` exactly as the Wellplate tab's Start would.

    Order: channels are validated first (nothing is touched on failure), then regions are rebuilt
    (explicit FOV lists win over centers; `wells` overrides both), then every controller field is set
    through its setter — including the sticky ones a previous GUI run may have left behind. Does not
    call start_new_experiment or run_acquisition. Raises ValueError with a user-readable message.
    """
    _validate_channels(microscope, data.channel_names)
    valid_z_configs = set(control._def.Z_STACKING_CONFIG_MAP.values())
    if data.z_stacking_config not in valid_z_configs:
        raise ValueError(
            f"Unknown z_stacking_config '{data.z_stacking_config}'; expected one of {sorted(valid_z_configs)}"
        )
    if data.z_stack_order not in control._def.Z_STACK_ORDERS:
        raise ValueError(
            f"Unknown z_stack_order '{data.z_stack_order}'; expected one of {list(control._def.Z_STACK_ORDERS)}"
        )
    _configure_regions(scan_coordinates, microscope, data, wells)

    controller.set_NX(1)  # grids are expanded into FOVs by the region builders
    controller.set_NY(1)
    controller.set_NZ(data.nz)
    controller.set_deltaZ(data.delta_z_um)
    controller.set_Nt(data.nt)
    controller.set_deltat(data.delta_t_s)
    controller.set_af_flag(data.contrast_af)
    controller.set_reflection_af_flag(data.laser_af)
    controller.set_laser_af_per_stack(data.laser_af_per_stack)
    controller.set_use_piezo(data.use_piezo)
    controller.z_stacking_config = data.z_stacking_config
    controller.set_z_stack_order(data.z_stack_order)
    if data.z_range_mm:
        controller.set_z_range(float(data.z_range_mm[0]), float(data.z_range_mm[1]))
    else:
        controller.z_range = None  # run_acquisition derives it from the current z and the stack
    controller.set_piezo_z_range_um(data.piezo_z_range_um)
    controller.set_focus_map(None)
    controller.set_region_laser_af_offsets({})
    controller.set_skip_saving(data.skip_saving)
    controller.set_widget_type(data.widget_type)
    controller.set_scan_size(float(data.scan_size_mm or 0.0))
    controller.set_overlap_percent(float(data.overlap_percent))
    controller.set_xy_mode(data.xy_mode)
    controller.set_selected_configurations(data.channel_names)
    selected = [c.name for c in controller.selected_configurations]
    if len(selected) != len(data.channel_names):
        missing = sorted(set(data.channel_names) - set(selected))
        raise ValueError(f"Channels not available for the current objective: {missing}")

    fov_lists = scan_coordinates.region_fov_coordinates
    return AppliedSettings(
        regions=len(fov_lists),
        fovs=sum(len(coords) for coords in fov_lists.values()),
        channels=list(data.channel_names),
        nz=data.nz,
    )


def pixel_size_metadata(objective_store, camera) -> dict:
    """The effective pixel size of the current objective and its provenance (spec B §4.7), for
    acquisition parameters.json, the acquisition YAML and the Zarr attributes: `pixel_size_um` is the
    seam's factor x the binned sensor pixel, `pixel_size_source` is "calibrated" or "nominal", and
    `pixel_calibration_measured_at` is the calibration's timestamp (None when nominal)."""
    name = objective_store.current_objective
    return {
        "pixel_size_um": objective_store.get_pixel_size_factor() * camera.get_pixel_size_binned_um(),
        "pixel_size_source": objective_store.pixel_size_source(name),
        "pixel_calibration_measured_at": objective_store.pixel_calibration_measured_at(name),
    }


def image_to_stage_metadata(objective_store) -> dict:
    """How the current objective's images lie on the stage (squid.objective_calibration.placement), for the
    same files as pixel_size_metadata: matrix with the camera rotation, and XY offset. None when uncalibrated."""
    placement = objective_store.image_placement(objective_store.current_objective)
    return {"image_to_stage": placement.to_metadata() if placement is not None else None}


def pixel_size_um_from_acquisition_parameters(params: dict) -> float:
    """The pixel size an acquisition was taken at, from its acquisition parameters.json (spec B §4.7):
    the recorded `pixel_size_um` when present, else the legacy reconstruction from the nominal optics
    (sensor pixel x objective focal length / tube lens) that older datasets need."""
    recorded = params.get("pixel_size_um")
    if recorded is not None and float(recorded) > 0:
        return float(recorded)
    objective = params["objective"]
    obj_focal_length_mm = objective["tube_lens_f_mm"] / objective["magnification"]
    actual_mag = params["tube_lens_mm"] / obj_focal_length_mm
    return params["sensor_pixel_size_um"] / actual_mag


def export_acquisition_settings(controller, scan_coordinates, objective_store, camera) -> Tuple[dict, dict]:
    """The controller's current settings and ScanCoordinates as two plain dicts (a protocol's
    `imaging.settings` / `imaging.coordinates` blocks). Read after the widget pushed its controls."""
    current_objective = objective_store.current_objective
    objective_dict = objective_store.objectives_dict.get(current_objective, {})
    settings = {
        "objective": {
            "name": current_objective,
            "magnification": objective_dict.get("magnification"),
            "NA": objective_dict.get("NA"),
            **pixel_size_metadata(objective_store, camera),
            "camera_binning": list(camera.get_binning()) if hasattr(camera, "get_binning") else None,
            "sensor_pixel_size_um": camera.get_pixel_size_binned_um(),
        },
        "channels": [ch.name for ch in controller.selected_configurations],
        "z_stack": {
            "nz": int(controller.NZ),
            "delta_z_um": float(controller.deltaZ) * 1000.0,
            "config": serialize_for_yaml(controller.z_stacking_config),
            "order": controller.z_stack_order,
            "use_piezo": bool(controller.use_piezo),
            "z_range_mm": [float(v) for v in controller.z_range] if controller.z_range else None,
            "piezo_z_range_um": (
                [float(v) for v in controller.piezo_z_range_um] if controller.piezo_z_range_um else None
            ),
        },
        "autofocus": {
            "contrast_af": bool(controller.do_autofocus),
            "laser_af": bool(controller.do_reflection_af),
            "laser_af_per_stack": bool(controller.laser_af_per_stack),
        },
        "widget_type": controller.widget_type,
        "xy_mode": controller.xy_mode,
        "scan_size_mm": float(controller.scan_size_mm),
        "overlap_percent": float(controller.overlap_percent),
        "skip_saving": bool(controller.skip_saving),
    }
    coordinates = {
        "wellplate_format": getattr(scan_coordinates, "format", None),
        "regions": [
            {
                "name": name,
                "center_mm": [float(c) for c in scan_coordinates.region_centers.get(name, [])],
                "shape": scan_coordinates.region_shapes.get(name, "Manual"),
                "fovs": [[float(v) for v in fov] for fov in fovs],
            }
            for name, fovs in scan_coordinates.region_fov_coordinates.items()
        ],
    }
    return serialize_for_yaml(settings), serialize_for_yaml(coordinates)


def acquisition_data_from_blocks(settings: dict, coordinates: dict) -> AcquisitionYAMLData:
    """Turn a settings block + a coordinates block into the loader's dataclass. Imaging steps are single
    timepoints, so nt is forced to 1."""
    objective = settings.get("objective") or {}
    z_stack = settings.get("z_stack") or {}
    autofocus = settings.get("autofocus") or {}
    binning = objective.get("camera_binning")
    widget_type = settings.get("widget_type", "wellplate")
    regions = [dict(r) for r in (coordinates.get("regions") or [])]
    z_stack_order = parse_z_stack_order(z_stack.get("order"))
    return AcquisitionYAMLData(
        widget_type=widget_type,
        xy_mode=settings.get("xy_mode", "Load Coordinates"),
        objective_name=objective.get("name"),
        objective_magnification=objective.get("magnification"),
        objective_pixel_size_um=objective.get("pixel_size_um"),
        camera_binning=tuple(binning) if binning and len(binning) == 2 else None,
        nz=int(z_stack.get("nz", 1)),
        delta_z_um=float(z_stack.get("delta_z_um", 1.0)),
        z_stacking_config=str(z_stack.get("config", "FROM CENTER")),
        z_stack_order=z_stack_order,
        use_piezo=bool(z_stack.get("use_piezo", False)),
        nt=1,
        delta_t_s=0.0,
        channel_names=list(settings.get("channels") or []),
        contrast_af=bool(autofocus.get("contrast_af", False)),
        laser_af=bool(autofocus.get("laser_af", False)),
        laser_af_per_stack=parse_laser_af_per_stack(
            autofocus.get("laser_af_per_stack"),
            laser_af=bool(autofocus.get("laser_af", False)),
            z_stack_order=z_stack_order,
        ),
        scan_size_mm=settings.get("scan_size_mm"),
        overlap_percent=float(settings.get("overlap_percent", 10.0)),
        scan_shape=None,
        wellplate_regions=regions if widget_type == "wellplate" else None,
        flexible_positions=regions if widget_type != "wellplate" else None,
        wellplate_format=coordinates.get("wellplate_format"),
        z_range_mm=parse_range(z_stack.get("z_range_mm")),
        piezo_z_range_um=parse_range(z_stack.get("piezo_z_range_um")),
        skip_saving=bool(settings.get("skip_saving", False)),
    )
