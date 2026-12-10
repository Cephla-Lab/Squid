"""
Unit tests for acquisition configuration models.

Tests the Pydantic models in control/models/ for:
- IlluminationChannelConfig
- ConfocalConfig
- CameraMappingsConfig
- AcquisitionChannel, GeneralChannelConfig, ObjectiveChannelConfig
- LaserAFConfig
"""

import pytest
from pydantic import ValidationError

from control.models import (
    AcquisitionChannel,
    AcquisitionChannelOverride,
    CameraHardwareInfo,
    CameraMappingsConfig,
    CameraPropertyBindings,
    CameraSettings,
    ConfocalConfig,
    ConfocalSettings,
    FilterWheelDefinition,
    FilterWheelType,
    GeneralChannelConfig,
    IlluminationChannel,
    IlluminationChannelConfig,
    IlluminationSettings,
    LaserAFConfig,
    ObjectiveChannelConfig,
)
from control.models.illumination_config import (
    DEFAULT_LED_COLOR,
    DEFAULT_WAVELENGTH_COLORS,
    IlluminationType,
)
from control._def import SpotDetectionMode, SpotDetector


class TestIlluminationChannelConfig:
    """Tests for IlluminationChannel and IlluminationChannelConfig models."""

    def test_illumination_channel_creation(self):
        """Test creating an illumination channel with required fields."""
        channel = IlluminationChannel(
            name="Fluorescence 488nm",
            type=IlluminationType.EPI_ILLUMINATION,
            wavelength_nm=488,
            controller_port="D2",
        )
        assert channel.name == "Fluorescence 488nm"
        assert channel.type == IlluminationType.EPI_ILLUMINATION
        assert channel.wavelength_nm == 488
        assert channel.controller_port == "D2"
        assert channel.intensity_calibration_file is None  # Default

    def test_illumination_channel_led_matrix(self):
        """Test creating an LED matrix channel without wavelength."""
        channel = IlluminationChannel(
            name="BF LED matrix full",
            type=IlluminationType.TRANSILLUMINATION,
            wavelength_nm=None,
            controller_port="USB1",  # USB port encodes the LED pattern
        )
        assert channel.wavelength_nm is None
        assert channel.type == IlluminationType.TRANSILLUMINATION
        assert channel.controller_port == "USB1"

    def test_illumination_channel_with_calibration(self):
        """Test channel with intensity calibration file."""
        channel = IlluminationChannel(
            name="Fluorescence 405nm",
            type=IlluminationType.EPI_ILLUMINATION,
            wavelength_nm=405,
            controller_port="D1",
            intensity_calibration_file="405.csv",
        )
        assert channel.intensity_calibration_file == "405.csv"

    def test_illumination_channel_config_get_by_name(self):
        """Test getting channel by name from config."""
        config = IlluminationChannelConfig(
            version=1,
            channels=[
                IlluminationChannel(
                    name="Channel A",
                    type=IlluminationType.EPI_ILLUMINATION,
                    controller_port="D1",
                    wavelength_nm=405,
                ),
                IlluminationChannel(
                    name="Channel B",
                    type=IlluminationType.TRANSILLUMINATION,
                    controller_port="USB1",
                    led_matrix_pattern="full",
                ),
            ],
        )

        found = config.get_channel_by_name("Channel A")
        assert found is not None
        assert found.name == "Channel A"

        not_found = config.get_channel_by_name("Nonexistent")
        assert not_found is None

    def test_illumination_channel_config_get_source_code(self):
        """Test resolving source code from controller port mapping."""
        config = IlluminationChannelConfig(
            version=1,
            controller_port_mapping={
                "D1": 11,
                "D2": 12,
                "USB1": 0,
                "USB4": 3,  # USB ports encode LED patterns
            },
            channels=[
                IlluminationChannel(
                    name="Laser 405",
                    type=IlluminationType.EPI_ILLUMINATION,
                    controller_port="D1",
                    wavelength_nm=405,
                ),
                IlluminationChannel(
                    name="BF LED",
                    type=IlluminationType.TRANSILLUMINATION,
                    controller_port="USB4",  # dark_field pattern
                ),
            ],
        )

        # Test laser channel - should get source code from controller_port_mapping
        laser = config.get_channel_by_name("Laser 405")
        assert config.get_source_code(laser) == 11

        # Test LED channel - should get source code from controller_port_mapping (USB port)
        led = config.get_channel_by_name("BF LED")
        assert config.get_source_code(led) == 3

    def test_illumination_channel_config_get_by_source_code(self):
        """Test getting channel by source code."""
        config = IlluminationChannelConfig(
            version=1,
            controller_port_mapping={"D1": 11},
            channels=[
                IlluminationChannel(
                    name="Channel A",
                    type=IlluminationType.EPI_ILLUMINATION,
                    controller_port="D1",
                    wavelength_nm=405,
                ),
            ],
        )

        found = config.get_channel_by_source_code(11)
        assert found is not None
        assert found.name == "Channel A"

        not_found = config.get_channel_by_source_code(99)
        assert not_found is None

    def test_default_wavelength_colors(self):
        """Test default color mapping for common wavelengths."""
        assert 405 in DEFAULT_WAVELENGTH_COLORS
        assert 488 in DEFAULT_WAVELENGTH_COLORS
        assert 561 in DEFAULT_WAVELENGTH_COLORS
        assert 638 in DEFAULT_WAVELENGTH_COLORS
        assert DEFAULT_LED_COLOR == "#FFFFFF"


class TestConfocalConfig:
    """Tests for ConfocalConfig model."""

    def test_confocal_config_creation(self):
        """Test creating a confocal config."""
        config = ConfocalConfig(
            version=1,
            filter_wheels=[
                FilterWheelDefinition(
                    name="Emission 1",
                    id=1,
                    type=FilterWheelType.EMISSION,
                    positions={1: "ET520/40", 2: "ET680/42"},
                ),
                FilterWheelDefinition(
                    name="Emission 2",
                    id=2,
                    type=FilterWheelType.EMISSION,
                    positions={1: "ET750/60"},
                ),
            ],
            public_properties=["emission_filter_wheel_position"],
            objective_specific_properties=["illumination_iris", "emission_iris"],
        )
        assert config.version == 1
        assert len(config.filter_wheels) == 2

    def test_confocal_config_get_filter_name(self):
        """Test getting filter name by wheel and slot."""
        config = ConfocalConfig(
            filter_wheels=[
                FilterWheelDefinition(
                    type=FilterWheelType.EMISSION,
                    positions={1: "ET520/40", 2: "ET680/42"},
                ),
            ],
        )

        assert config.get_filter_name(1, 1) == "ET520/40"
        assert config.get_filter_name(1, 2) == "ET680/42"
        assert config.get_filter_name(1, 3) is None  # Slot not found
        assert config.get_filter_name(2, 1) is None  # Wheel not found

    def test_confocal_config_has_property(self):
        """Test checking if property is available."""
        config = ConfocalConfig(
            public_properties=["emission_filter_wheel_position"],
            objective_specific_properties=["illumination_iris"],
        )

        assert config.has_property("emission_filter_wheel_position") is True
        assert config.has_property("illumination_iris") is True
        assert config.has_property("nonexistent") is False

    def test_confocal_config_empty(self):
        """Test confocal config with no filter wheels."""
        config = ConfocalConfig()
        assert config.filter_wheels == []
        assert config.get_filter_name(1, 1) is None

    def test_confocal_config_get_wheel_names(self):
        """Test getting list of confocal filter wheel names."""
        config = ConfocalConfig(
            filter_wheels=[
                FilterWheelDefinition(name="Em1", id=1, type=FilterWheelType.EMISSION, positions={1: "Empty"}),
                FilterWheelDefinition(name="Em2", id=2, type=FilterWheelType.EMISSION, positions={1: "Empty"}),
            ],
        )
        names = config.get_wheel_names()
        assert names == ["Em1", "Em2"]

    def test_confocal_config_get_wheel_ids(self):
        """Test getting list of confocal filter wheel IDs."""
        config = ConfocalConfig(
            filter_wheels=[
                FilterWheelDefinition(name="Em1", id=1, type=FilterWheelType.EMISSION, positions={1: "Empty"}),
                FilterWheelDefinition(name="Em2", id=2, type=FilterWheelType.EMISSION, positions={1: "Empty"}),
            ],
        )
        ids = config.get_wheel_ids()
        assert ids == [1, 2]

    def test_confocal_config_get_first_wheel(self):
        """Test get_first_wheel() returns first wheel."""
        config = ConfocalConfig(
            filter_wheels=[
                FilterWheelDefinition(name="First", id=1, type=FilterWheelType.EMISSION, positions={1: "Empty"}),
                FilterWheelDefinition(name="Second", id=2, type=FilterWheelType.EMISSION, positions={1: "Empty"}),
            ],
        )
        first = config.get_first_wheel()
        assert first is not None
        assert first.name == "First"

    def test_confocal_config_get_first_wheel_empty(self):
        """Test get_first_wheel() returns None when empty."""
        config = ConfocalConfig()
        assert config.get_first_wheel() is None

    def test_confocal_config_get_wheels_by_type(self):
        """Test filtering confocal wheels by type."""
        config = ConfocalConfig(
            filter_wheels=[
                FilterWheelDefinition(name="Em1", id=1, type=FilterWheelType.EMISSION, positions={1: "Empty"}),
                FilterWheelDefinition(name="Ex1", id=2, type=FilterWheelType.EXCITATION, positions={1: "Empty"}),
                FilterWheelDefinition(name="Em2", id=3, type=FilterWheelType.EMISSION, positions={1: "Empty"}),
            ],
        )
        emission = config.get_wheels_by_type(FilterWheelType.EMISSION)
        assert len(emission) == 2
        assert all(w.type == FilterWheelType.EMISSION for w in emission)

    def test_confocal_config_get_emission_wheels(self):
        """Test convenience method for emission wheels."""
        config = ConfocalConfig(
            filter_wheels=[
                FilterWheelDefinition(name="Em1", id=1, type=FilterWheelType.EMISSION, positions={1: "Empty"}),
                FilterWheelDefinition(name="Ex1", id=2, type=FilterWheelType.EXCITATION, positions={1: "Empty"}),
            ],
        )
        emission = config.get_emission_wheels()
        assert len(emission) == 1
        assert emission[0].name == "Em1"

    def test_confocal_config_get_excitation_wheels(self):
        """Test convenience method for excitation wheels."""
        config = ConfocalConfig(
            filter_wheels=[
                FilterWheelDefinition(name="Em1", id=1, type=FilterWheelType.EMISSION, positions={1: "Empty"}),
                FilterWheelDefinition(name="Ex1", id=2, type=FilterWheelType.EXCITATION, positions={1: "Empty"}),
            ],
        )
        excitation = config.get_excitation_wheels()
        assert len(excitation) == 1
        assert excitation[0].name == "Ex1"

    def test_confocal_config_version_is_float(self):
        """Test that confocal config version is float for consistency."""
        config = ConfocalConfig()
        assert isinstance(config.version, float)
        assert config.version == 1.0

    def test_confocal_config_get_model_def_known(self):
        """Test that get_model_def returns definition for known model."""
        config = ConfocalConfig(model="xlight_v3")
        model_def = config.get_model_def()
        assert model_def is not None
        assert "illumination_iris" in model_def.objective_properties

    def test_confocal_config_get_model_def_none(self):
        """Test that get_model_def returns None when model is not set."""
        config = ConfocalConfig()
        assert config.get_model_def() is None

    def test_confocal_config_get_model_def_unknown_warns(self, caplog):
        """Test that get_model_def warns for unknown model name."""
        config = ConfocalConfig(model="xlight_v33")
        result = config.get_model_def()
        assert result is None
        assert "not found in registry" in caplog.text

    def test_confocal_config_single_wheel_defaults(self):
        """Test that single confocal wheel gets default id=1 and name from type."""
        # When only one wheel is provided without id/name, defaults should be applied
        config = ConfocalConfig(
            filter_wheels=[FilterWheelDefinition(type=FilterWheelType.EMISSION, positions={1: "Empty"})]
        )
        assert config.filter_wheels[0].id == 1
        assert config.filter_wheels[0].name == "Emission Wheel"

    def test_confocal_config_single_excitation_wheel_defaults(self):
        """Test that single excitation wheel gets correct default name."""
        config = ConfocalConfig(
            filter_wheels=[FilterWheelDefinition(type=FilterWheelType.EXCITATION, positions={1: "Empty"})]
        )
        assert config.filter_wheels[0].id == 1
        assert config.filter_wheels[0].name == "Excitation Wheel"


class TestCameraMappingsConfig:
    """Tests for CameraMappingsConfig model."""

    def test_camera_mappings_creation(self):
        """Test creating camera mappings config."""
        config = CameraMappingsConfig(
            version=1,
            hardware_connection_info={
                "camera_1": CameraHardwareInfo(filter_wheel_id=1),
            },
            property_bindings={
                "camera_1": CameraPropertyBindings(dichroic_position=1),
            },
        )
        assert config.version == 1
        assert "camera_1" in config.hardware_connection_info

    def test_camera_mappings_get_hardware_info(self):
        """Test getting hardware info for a camera."""
        config = CameraMappingsConfig(
            hardware_connection_info={
                "camera_1": CameraHardwareInfo(filter_wheel_id=1),
            },
        )

        hw = config.get_hardware_info("camera_1")
        assert hw is not None
        assert hw.filter_wheel_id == 1

        assert config.get_hardware_info("camera_2") is None

    def test_camera_mappings_has_confocal(self):
        """Test checking if confocal is in light path."""
        from control.models.camera_config import ConfocalCameraSettings

        # Without confocal
        config_no_confocal = CameraMappingsConfig(
            hardware_connection_info={
                "camera_1": CameraHardwareInfo(filter_wheel_id=1),
            },
        )
        assert config_no_confocal.has_confocal_in_light_path("camera_1") is False

        # With confocal
        config_with_confocal = CameraMappingsConfig(
            hardware_connection_info={
                "camera_1": CameraHardwareInfo(confocal_settings=ConfocalCameraSettings(filter_wheel_id=1)),
            },
        )
        assert config_with_confocal.has_confocal_in_light_path("camera_1") is True


class TestAcquisitionConfig:
    """Tests for acquisition channel config models."""

    def test_camera_settings_required_fields(self):
        """Test that exposure_time_ms and gain_mode are required (schema v1.0)."""
        # Should work with required fields
        settings = CameraSettings(
            exposure_time_ms=20.0,
            gain_mode=10.0,
        )
        assert settings.exposure_time_ms == 20.0
        assert settings.gain_mode == 10.0
        # Note: display_color is now at AcquisitionChannel level in v1.1

        # Should fail without required fields
        with pytest.raises(ValidationError):
            CameraSettings()

    def test_confocal_settings_defaults(self):
        """Test confocal settings have correct defaults (schema v1.0).

        Note: confocal_filter_wheel and confocal_filter_position removed in v1.0.
        Filter wheel is now resolved via hardware_bindings.yaml based on camera ID.
        """
        settings = ConfocalSettings()
        # Only iris settings remain (objective-specific)
        assert settings.illumination_iris is None
        assert settings.emission_iris is None

    def test_illumination_settings_required_fields(self):
        """Test that intensity is required.

        Note: z_offset_um moved to AcquisitionChannel level in v1.0.
        """
        settings = IlluminationSettings(
            illumination_channel="Fluorescence 488nm",
            intensity=20.0,
        )
        assert settings.illumination_channel == "Fluorescence 488nm"
        assert settings.intensity == 20.0

        # Should fail without required intensity field
        with pytest.raises(ValidationError):
            IlluminationSettings()

    def test_acquisition_channel_creation(self):
        """Test creating an acquisition channel (schema v1.0).

        Note: camera is now int ID (null for single-camera systems).
        confocal_settings removed; iris settings in confocal_override only.
        """
        channel = AcquisitionChannel(
            name="488 nm",
            display_color="#00FF00",
            camera=1,  # Camera ID (int), not name
            illumination_settings=IlluminationSettings(
                illumination_channel="Fluorescence 488nm",
                intensity=20.0,
            ),
            camera_settings=CameraSettings(exposure_time_ms=25.0, gain_mode=10.0),
        )
        assert channel.name == "488 nm"
        assert channel.display_color == "#00FF00"
        assert channel.camera == 1
        assert channel.camera_settings.exposure_time_ms == 25.0
        assert channel.z_offset_um == 0.0  # Default
        assert channel.confocal_override is None

    def test_acquisition_channel_enabled_field(self):
        """Test enabled field in acquisition channel (schema v1.0)."""
        # Default should be enabled=True
        channel = AcquisitionChannel(
            name="Test Channel",
            illumination_settings=IlluminationSettings(
                illumination_channel="488nm",
                intensity=50.0,
            ),
            camera_settings=CameraSettings(exposure_time_ms=20.0, gain_mode=10.0),
        )
        assert channel.enabled is True

        # Can explicitly set enabled=False
        disabled_channel = AcquisitionChannel(
            name="Disabled Channel",
            enabled=False,
            illumination_settings=IlluminationSettings(
                illumination_channel="488nm",
                intensity=50.0,
            ),
            camera_settings=CameraSettings(exposure_time_ms=20.0, gain_mode=10.0),
        )
        assert disabled_channel.enabled is False

        # enabled field should be preserved in get_effective_settings
        disabled_with_override = AcquisitionChannel(
            name="Test",
            enabled=False,
            illumination_settings=IlluminationSettings(
                illumination_channel="488nm",
                intensity=50.0,
            ),
            camera_settings=CameraSettings(exposure_time_ms=20.0, gain_mode=10.0),
            confocal_override=AcquisitionChannelOverride(
                camera_settings=CameraSettings(exposure_time_ms=50.0, gain_mode=10.0),
            ),
        )
        effective = disabled_with_override.get_effective_settings(confocal_mode=True)
        assert effective.enabled is False

    def test_acquisition_channel_with_confocal(self):
        """Test acquisition channel with confocal hardware settings and override (schema v1.0).

        Iris settings are in confocal_hardware_settings (channel level).
        confocal_override only has camera/illumination diffs.
        """
        channel = AcquisitionChannel(
            name="488 nm",
            display_color="#00FF00",
            illumination_settings=IlluminationSettings(
                illumination_channel="Fluorescence 488nm",
                intensity=20.0,
            ),
            camera_settings=CameraSettings(exposure_time_ms=25.0, gain_mode=10.0),
            confocal_hardware_settings=ConfocalSettings(
                illumination_iris=50.0,
                emission_iris=75.0,
            ),
            confocal_override=AcquisitionChannelOverride(
                camera_settings=CameraSettings(exposure_time_ms=50.0, gain_mode=10.0),
            ),
        )
        assert channel.confocal_hardware_settings is not None
        assert channel.confocal_hardware_settings.illumination_iris == 50.0
        assert channel.confocal_hardware_settings.emission_iris == 75.0
        assert channel.confocal_override is not None

    def test_acquisition_channel_effective_settings_no_confocal(self):
        """Test get_effective_settings without confocal mode (schema v1.0)."""
        channel = AcquisitionChannel(
            name="488 nm",
            display_color="#00FF00",
            illumination_settings=IlluminationSettings(
                illumination_channel="Fluorescence 488nm",
                intensity=20.0,
            ),
            camera_settings=CameraSettings(exposure_time_ms=25.0, gain_mode=10.0),
            confocal_override=AcquisitionChannelOverride(
                camera_settings=CameraSettings(exposure_time_ms=50.0, gain_mode=10.0),
            ),
        )

        # Without confocal mode, should return original settings
        effective = channel.get_effective_settings(confocal_mode=False)
        assert effective.camera_settings.exposure_time_ms == 25.0

    def test_acquisition_channel_effective_settings_with_confocal(self):
        """Test get_effective_settings with confocal mode (schema v1.0)."""
        channel = AcquisitionChannel(
            name="488 nm",
            display_color="#00FF00",
            illumination_settings=IlluminationSettings(
                illumination_channel="Fluorescence 488nm",
                intensity=20.0,
            ),
            camera_settings=CameraSettings(exposure_time_ms=25.0, gain_mode=10.0),
            confocal_override=AcquisitionChannelOverride(
                camera_settings=CameraSettings(exposure_time_ms=50.0, gain_mode=10.0),
            ),
        )

        # With confocal mode, should apply override
        effective = channel.get_effective_settings(confocal_mode=True)
        assert effective.camera_settings.exposure_time_ms == 50.0

    def test_effective_settings_preserves_illumination_channel(self):
        """Confocal override must not wipe illumination_channel from the base."""
        channel = AcquisitionChannel(
            name="488 nm",
            display_color="#00FF00",
            illumination_settings=IlluminationSettings(
                illumination_channel="Fluorescence 488nm",
                intensity=20.0,
            ),
            camera_settings=CameraSettings(exposure_time_ms=25.0, gain_mode=10.0),
            confocal_override=AcquisitionChannelOverride(
                illumination_settings=IlluminationSettings(intensity=80.0),
            ),
        )

        effective = channel.get_effective_settings(confocal_mode=True)

        # illumination_channel must be preserved from base
        assert effective.illumination_settings.illumination_channel == "Fluorescence 488nm"
        # intensity must come from override
        assert effective.illumination_settings.intensity == 80.0

    def test_effective_settings_does_not_share_override_references(self):
        """Mutating the effective channel must not corrupt the stored confocal_override."""
        channel = AcquisitionChannel(
            name="488 nm",
            display_color="#00FF00",
            illumination_settings=IlluminationSettings(
                illumination_channel="Fluorescence 488nm",
                intensity=20.0,
            ),
            camera_settings=CameraSettings(exposure_time_ms=25.0, gain_mode=10.0),
            confocal_override=AcquisitionChannelOverride(
                camera_settings=CameraSettings(exposure_time_ms=50.0, gain_mode=10.0),
                illumination_settings=IlluminationSettings(intensity=80.0),
            ),
        )

        effective = channel.get_effective_settings(confocal_mode=True)

        # Mutate the effective channel (simulates UI edit)
        effective.exposure_time = 999.0
        effective.illumination_intensity = 1.0

        # The stored override must be unchanged
        assert channel.confocal_override.camera_settings.exposure_time_ms == 50.0
        assert channel.confocal_override.illumination_settings.intensity == 80.0

        # A second call must still return the original override values
        effective2 = channel.get_effective_settings(confocal_mode=True)
        assert effective2.camera_settings.exposure_time_ms == 50.0
        assert effective2.illumination_settings.intensity == 80.0
        # illumination_channel must be preserved even with combined overrides
        assert effective2.illumination_settings.illumination_channel == "Fluorescence 488nm"

    def test_effective_settings_confocal_without_override(self):
        """confocal_mode=True with no confocal_override returns self unchanged."""
        channel = AcquisitionChannel(
            name="488 nm",
            display_color="#00FF00",
            illumination_settings=IlluminationSettings(
                illumination_channel="Fluorescence 488nm",
                intensity=20.0,
            ),
            camera_settings=CameraSettings(exposure_time_ms=25.0, gain_mode=10.0),
        )

        effective = channel.get_effective_settings(confocal_mode=True)
        assert effective is channel

    def test_general_channel_config(self):
        """Test GeneralChannelConfig creation and methods (schema v1.0)."""
        config = GeneralChannelConfig(
            version=1.0,
            channels=[
                AcquisitionChannel(
                    name="Channel A",
                    display_color="#00FF00",
                    illumination_settings=IlluminationSettings(
                        illumination_channel="A",
                        intensity=20.0,
                    ),
                    camera_settings=CameraSettings(exposure_time_ms=20.0, gain_mode=10.0),
                ),
            ],
        )

        assert config.version == 1.0
        assert len(config.channels) == 1

        found = config.get_channel_by_name("Channel A")
        assert found is not None
        assert found.name == "Channel A"

        assert config.get_channel_by_name("Nonexistent") is None

    def test_objective_channel_config(self):
        """Test ObjectiveChannelConfig creation (schema v1.0)."""
        config = ObjectiveChannelConfig(
            version=1.0,
            channels=[
                AcquisitionChannel(
                    name="Channel A",
                    display_color="#00FF00",
                    illumination_settings=IlluminationSettings(
                        illumination_channel="A",
                        intensity=25.0,
                    ),
                    camera_settings=CameraSettings(exposure_time_ms=30.0, gain_mode=10.0),
                ),
            ],
        )

        assert config.version == 1.0
        found = config.get_channel_by_name("Channel A")
        assert found is not None


class TestLaserAFConfig:
    """Tests for LaserAFConfig model."""

    def test_laser_af_config_defaults(self):
        """Test LaserAFConfig defaults match _def.py values."""
        import control._def as _def

        config = LaserAFConfig()
        assert config.version == 1
        assert config.x_offset == 0
        assert config.y_offset == 0
        assert config.width == _def.LASER_AF_CROP_WIDTH
        assert config.height == _def.LASER_AF_CROP_HEIGHT
        assert config.pixel_to_um == 1.0
        assert config.has_reference is False
        assert config.laser_af_range == float(_def.LASER_AF_RANGE)
        assert config.spot_detection_mode == SpotDetectionMode(_def.LASER_AF_SPOT_DETECTION_MODE)
        assert config.laser_af_averaging_n == _def.LASER_AF_AVERAGING_N
        assert config.correlation_threshold == _def.CORRELATION_THRESHOLD
        assert config.min_peak_prominence == _def.LASER_AF_MIN_PEAK_PROMINENCE
        assert config.focus_camera_exposure_time_ms == float(_def.FOCUS_CAMERA_EXPOSURE_TIME_MS)
        assert config.focus_camera_analog_gain == float(_def.FOCUS_CAMERA_ANALOG_GAIN)
        assert config.displacement_success_window_pixels == float(_def.DISPLACEMENT_SUCCESS_WINDOW_PIXELS)
        assert config.search_for_spot is _def.LASER_AF_SEARCH_FOR_SPOT
        assert config.search_range_down_um == float(_def.LASER_AF_SEARCH_RANGE_DOWN_UM)
        assert config.search_range_up_um == float(_def.LASER_AF_SEARCH_RANGE_UP_UM)
        assert config.spot_crop_size == _def.SPOT_CROP_SIZE
        assert config.pixel_to_um_calibration_distance == _def.PIXEL_TO_UM_CALIBRATION_DISTANCE
        assert config.y_window == _def.LASER_AF_Y_WINDOW
        assert config.x_window == _def.LASER_AF_X_WINDOW
        assert config.min_peak_width == float(_def.LASER_AF_MIN_PEAK_WIDTH)
        assert config.min_peak_distance == float(_def.LASER_AF_MIN_PEAK_DISTANCE)
        assert config.spot_spacing == float(_def.LASER_AF_SPOT_SPACING)
        assert config.filter_sigma == _def.LASER_AF_FILTER_SIGMA
        assert config.spot_detector == SpotDetector.LINE_PROFILE
        assert config.cc_threshold == float(_def.LASER_AF_CC_THRESHOLD)
        assert config.cc_min_area == _def.LASER_AF_CC_MIN_AREA
        assert config.cc_max_area == _def.LASER_AF_CC_MAX_AREA
        assert config.cc_row_tolerance == float(_def.LASER_AF_CC_ROW_TOLERANCE)
        assert config.cc_max_aspect_ratio == float(_def.LASER_AF_CC_MAX_ASPECT_RATIO)
        assert config.cc_filter_sigma == float(_def.LASER_AF_CC_FILTER_SIGMA)
        assert config.initialize_crop_width == _def.LASER_AF_INITIALIZE_CROP_WIDTH
        assert config.initialize_crop_height == _def.LASER_AF_INITIALIZE_CROP_HEIGHT

    def test_laser_af_config_custom_values(self):
        """Test LaserAFConfig with custom values."""
        config = LaserAFConfig(
            x_offset=100,
            y_offset=200,
            width=1024,
            height=512,
            pixel_to_um=0.5,
            has_reference=True,
            spot_detection_mode="single",
        )
        assert config.x_offset == 100
        assert config.y_offset == 200
        assert config.width == 1024
        assert config.height == 512
        assert config.pixel_to_um == 0.5
        assert config.has_reference is True
        assert config.spot_detection_mode == SpotDetectionMode.SINGLE

    def test_laser_af_config_with_reference_image(self):
        """Test LaserAFConfig with reference image data."""
        config = LaserAFConfig(
            has_reference=True,
            reference_image="base64encodeddata",
            reference_image_shape=[256, 1536],
            reference_image_dtype="float32",
        )
        assert config.reference_image == "base64encodeddata"
        assert config.reference_image_shape == [256, 1536]
        assert config.reference_image_dtype == "float32"

    def test_laser_af_config_spot_detection_mode(self):
        """Test spot detection mode getter."""
        from control._def import SpotDetectionMode

        config = LaserAFConfig(spot_detection_mode="multi_left")
        mode = config.get_spot_detection_mode()
        assert mode == SpotDetectionMode.MULTI_LEFT

    def test_laser_af_config_rejects_unknown_mode(self):
        with pytest.raises(ValidationError):
            LaserAFConfig(spot_detection_mode="dual_centre")

    def test_laser_af_config_reads_a_profile_with_the_success_window_in_um_and_drops_it(self):
        """The window in um was saved in every profile and was never applied. The one in pixels is."""
        config = LaserAFConfig(displacement_success_window_um=1.0)

        assert config.displacement_success_window_pixels == 300.0
        assert "displacement_success_window_um" not in config.model_dump()

    def test_laser_af_config_rejects_a_setting_it_does_not_know(self):
        with pytest.raises(ValidationError):
            LaserAFConfig(displacement_success_window=1.0)

    def test_laser_af_config_detects_by_line_profile_unless_told_otherwise(self):
        """The connected-components detector is opt-in: a profile from before it has no detector, and keeps its own."""
        assert LaserAFConfig().spot_detector == SpotDetector.LINE_PROFILE
        assert LaserAFConfig(spot_detector="connected_components").spot_detector == SpotDetector.CONNECTED_COMPONENTS

    def test_laser_af_config_takes_no_detector_from_the_machine_configuration(self, monkeypatch):
        """A machine's .ini has defaults for the settings of the detectors, not for which detector. A profile saved
        before there were two names none: a machine default would change the detector under its reference."""
        import control._def as _def

        monkeypatch.setattr(_def, "LASER_AF_SPOT_DETECTOR", "connected_components", raising=False)
        monkeypatch.setattr(_def, "LASER_AF_CC_MAX_AREA", 9000)

        saved_before_there_were_two = LaserAFConfig(x_reference=760.0, has_reference=True)

        assert saved_before_there_were_two.spot_detector == SpotDetector.LINE_PROFILE
        assert LaserAFConfig().spot_detector == SpotDetector.LINE_PROFILE
        assert saved_before_there_were_two.cc_max_area == 9000

    def test_laser_af_config_rejects_unknown_detector(self):
        with pytest.raises(ValidationError):
            LaserAFConfig(spot_detector="blob")

    def test_laser_af_config_gives_the_line_profile_detector_its_own_settings(self):
        config = LaserAFConfig(
            y_window=80,
            x_window=25,
            min_peak_width=8.0,
            min_peak_distance=12.0,
            min_peak_prominence=0.3,
            spot_spacing=90.0,
            filter_sigma=2.0,
            cc_threshold=40.0,
            cc_filter_sigma=3.0,
        )

        expected = {
            "detector": SpotDetector.LINE_PROFILE,
            "params": {
                "y_window": 80,
                "x_window": 25,
                "min_peak_width": 8.0,
                "min_peak_distance": 12.0,
                "min_peak_prominence": 0.3,
                "spot_spacing": 90.0,
            },
            "filter_sigma": 2.0,
        }
        assert config.spot_detection_arguments() == expected
        # the line profile finds the row of the spot itself, on the crop region or off it
        assert config.spot_detection_arguments(on_crop_region=False) == expected

    def test_laser_af_config_gives_the_connected_components_detector_its_own_settings(self):
        config = LaserAFConfig(
            spot_detector="connected_components",
            cc_threshold=40.0,
            cc_min_area=10,
            cc_max_area=9000,
            cc_row_tolerance=30.0,
            cc_max_aspect_ratio=2.0,
            cc_filter_sigma=3.0,
            filter_sigma=2.0,
            y_window=80,
        )

        assert config.spot_detection_arguments() == {
            "detector": SpotDetector.CONNECTED_COMPONENTS,
            "params": {
                "threshold": 40.0,
                "min_area": 10,
                "max_area": 9000,
                "row_tolerance": 30.0,
                "max_aspect_ratio": 2.0,
            },
            "filter_sigma": 3.0,
        }

    def test_laser_af_config_does_not_hold_a_spot_to_the_centre_row_off_the_crop_region(self):
        """Initialize looks for the spot on the whole sensor, where it can be on any row."""
        config = LaserAFConfig(spot_detector="connected_components", cc_row_tolerance=30.0)

        assert config.spot_detection_arguments(on_crop_region=False)["params"]["row_tolerance"] is None
        assert config.spot_detection_arguments(on_crop_region=True)["params"]["row_tolerance"] == 30.0

    def test_laser_af_config_filters_the_alignment_crops_only_with_connected_components(self):
        """With the line profile the check compares the crops as they are, as it did before there were two
        detectors."""
        assert LaserAFConfig(filter_sigma=2.0, cc_filter_sigma=3.0).alignment_filter_sigma is None
        assert LaserAFConfig(spot_detector="connected_components", cc_filter_sigma=3.0).alignment_filter_sigma == 3.0
        assert LaserAFConfig(spot_detector="connected_components", cc_filter_sigma=0.0).alignment_filter_sigma is None


class TestMergeChannelConfigs:
    """Tests for merge_channel_configs function (schema v1.0)."""

    def test_merge_basic(self):
        """Test basic merge of general and objective configs (schema v1.0).

        Note: camera is now int ID, z_offset_um is at channel level.
        """
        from control.models import merge_channel_configs

        general = GeneralChannelConfig(
            version=1.0,
            channels=[
                AcquisitionChannel(
                    name="488 nm",
                    display_color="#00FF00",
                    camera=1,  # Camera ID (int)
                    illumination_settings=IlluminationSettings(
                        illumination_channel="Fluorescence 488nm",
                        intensity=10.0,  # Will be overridden
                    ),
                    camera_settings=CameraSettings(
                        exposure_time_ms=10.0,  # Will be overridden
                        gain_mode=5.0,  # Will be overridden
                    ),
                    z_offset_um=5.0,  # z_offset is at channel level
                    filter_wheel="Emission Wheel",
                    filter_position=2,
                ),
            ],
        )

        objective = ObjectiveChannelConfig(
            version=1.0,
            channels=[
                AcquisitionChannel(
                    name="488 nm",
                    display_color="#FFFFFF",  # Should be ignored (from general)
                    illumination_settings=IlluminationSettings(
                        illumination_channel=None,  # Not in objective
                        intensity=25.0,
                    ),
                    camera_settings=CameraSettings(
                        exposure_time_ms=30.0,
                        gain_mode=15.0,
                        pixel_format="Mono12",
                    ),
                    # update_channel_setting() copies general's z_offset_um into the
                    # objective channel when auto-creating; mirror that here.
                    z_offset_um=5.0,
                ),
            ],
        )

        merged = merge_channel_configs(general, objective)

        assert len(merged) == 1
        ch = merged[0]

        # From general
        assert ch.illumination_settings.illumination_channel == "Fluorescence 488nm"
        assert ch.display_color == "#00FF00"  # v1.0: display_color at channel level
        assert ch.filter_wheel == "Emission Wheel"
        assert ch.filter_position == 2
        assert ch.camera == 1  # Camera ID from general

        # From objective (per-objective fields including z_offset_um)
        assert ch.z_offset_um == 5.0
        assert ch.illumination_settings.intensity == 25.0
        assert ch.camera_settings.exposure_time_ms == 30.0
        assert ch.camera_settings.gain_mode == 15.0
        assert ch.camera_settings.pixel_format == "Mono12"

    def test_merge_uses_objective_z_offset_when_it_differs_from_general(self):
        """Regression: z_offset_um is per-objective and must come from the objective channel.

        The UI persists captured offsets via update_channel_setting('ZOffset', ...) which
        writes to the objective config. If merge pulled from general here, the captured
        value would be silently ignored at acquisition time.
        """
        from control.models import merge_channel_configs

        general = GeneralChannelConfig(
            version=1.0,
            channels=[
                AcquisitionChannel(
                    name="488 nm",
                    display_color="#00FF00",
                    illumination_settings=IlluminationSettings(
                        illumination_channel="Fluorescence 488nm",
                        intensity=10.0,
                    ),
                    camera_settings=CameraSettings(exposure_time_ms=10.0, gain_mode=5.0),
                    z_offset_um=0.0,  # general's stale default
                ),
            ],
        )

        objective = ObjectiveChannelConfig(
            version=1.0,
            channels=[
                AcquisitionChannel(
                    name="488 nm",
                    display_color="#FFFFFF",
                    illumination_settings=IlluminationSettings(illumination_channel=None, intensity=25.0),
                    camera_settings=CameraSettings(exposure_time_ms=30.0, gain_mode=15.0),
                    z_offset_um=3.25,  # value captured via 'Use Current' button
                ),
            ],
        )

        merged = merge_channel_configs(general, objective)
        assert merged[0].z_offset_um == 3.25

    def test_merge_no_objective_override(self):
        """Test merge when objective has no override for a channel (schema v1.0)."""
        from control.models import merge_channel_configs

        general = GeneralChannelConfig(
            version=1.0,
            channels=[
                AcquisitionChannel(
                    name="405 nm",
                    display_color="#7700FF",
                    illumination_settings=IlluminationSettings(
                        illumination_channel="Fluorescence 405nm",
                        intensity=20.0,
                    ),
                    camera_settings=CameraSettings(
                        exposure_time_ms=20.0,
                        gain_mode=10.0,
                    ),
                ),
            ],
        )

        objective = ObjectiveChannelConfig(version=1.0, channels=[])

        merged = merge_channel_configs(general, objective)

        # Should use general settings as-is
        assert len(merged) == 1
        ch = merged[0]
        assert ch.name == "405 nm"
        assert ch.illumination_settings.intensity == 20.0
        assert ch.camera_settings.exposure_time_ms == 20.0

    def test_merge_with_confocal_override(self):
        """Test merge preserves confocal_hardware_settings and confocal_override from objective (schema v1.0).

        Iris settings are in confocal_hardware_settings (channel level).
        confocal_override only has camera/illumination diffs.
        """
        from control.models import merge_channel_configs

        general = GeneralChannelConfig(
            version=1.0,
            channels=[
                AcquisitionChannel(
                    name="488 nm",
                    display_color="#00FF00",
                    illumination_settings=IlluminationSettings(
                        illumination_channel="Fluorescence 488nm",
                        intensity=20.0,
                    ),
                    camera_settings=CameraSettings(exposure_time_ms=20.0, gain_mode=10.0),
                    filter_position=2,  # Filter position at channel level
                ),
            ],
        )

        objective = ObjectiveChannelConfig(
            version=1.0,
            channels=[
                AcquisitionChannel(
                    name="488 nm",
                    display_color="#FFFFFF",
                    illumination_settings=IlluminationSettings(
                        intensity=30.0,
                    ),
                    camera_settings=CameraSettings(exposure_time_ms=40.0, gain_mode=15.0),
                    confocal_hardware_settings=ConfocalSettings(
                        illumination_iris=50.0,
                        emission_iris=60.0,
                    ),
                    confocal_override=AcquisitionChannelOverride(
                        camera_settings=CameraSettings(exposure_time_ms=80.0, gain_mode=20.0),
                    ),
                ),
            ],
        )

        merged = merge_channel_configs(general, objective)
        ch = merged[0]

        # Filter position from general
        assert ch.filter_position == 2

        # Confocal hardware settings preserved from objective
        assert ch.confocal_hardware_settings is not None
        assert ch.confocal_hardware_settings.illumination_iris == 50.0
        assert ch.confocal_hardware_settings.emission_iris == 60.0
        # Confocal override preserved from objective
        assert ch.confocal_override is not None
        assert ch.confocal_override.camera_settings.exposure_time_ms == 80.0


class TestValidateIlluminationReferences:
    """Tests for validate_illumination_references function (schema v1.0)."""

    def test_valid_references(self):
        """Test validation passes with valid references."""
        from control.models import validate_illumination_references

        ill_config = IlluminationChannelConfig(
            version=1.0,
            channels=[
                IlluminationChannel(
                    name="Fluorescence 488nm",
                    type=IlluminationType.EPI_ILLUMINATION,
                    controller_port="D2",
                    wavelength_nm=488,
                ),
                IlluminationChannel(
                    name="BF LED full",
                    type=IlluminationType.TRANSILLUMINATION,
                    controller_port="USB1",
                ),
            ],
        )

        general = GeneralChannelConfig(
            version=1.0,
            channels=[
                AcquisitionChannel(
                    name="488 nm",
                    display_color="#00FF00",
                    illumination_settings=IlluminationSettings(
                        illumination_channel="Fluorescence 488nm",
                        intensity=20.0,
                    ),
                    camera_settings=CameraSettings(exposure_time_ms=20.0, gain_mode=10.0),
                ),
                AcquisitionChannel(
                    name="Brightfield",
                    display_color="#FFFFFF",
                    illumination_settings=IlluminationSettings(
                        illumination_channel="BF LED full",
                        intensity=5.0,
                    ),
                    camera_settings=CameraSettings(exposure_time_ms=10.0, gain_mode=5.0),
                ),
            ],
        )

        errors = validate_illumination_references(general, ill_config)
        assert len(errors) == 0

    def test_invalid_illumination_channel_reference(self):
        """Test validation fails with invalid illumination_channel reference."""
        from control.models import validate_illumination_references

        ill_config = IlluminationChannelConfig(
            version=1.0,
            channels=[
                IlluminationChannel(
                    name="Fluorescence 488nm",
                    type=IlluminationType.EPI_ILLUMINATION,
                    controller_port="D2",
                    wavelength_nm=488,
                ),
            ],
        )

        general = GeneralChannelConfig(
            version=1.0,
            channels=[
                AcquisitionChannel(
                    name="561 nm",
                    display_color="#FFFF00",
                    illumination_settings=IlluminationSettings(
                        illumination_channel="Fluorescence 561nm",  # Does not exist
                        intensity=20.0,
                    ),
                    camera_settings=CameraSettings(exposure_time_ms=20.0, gain_mode=10.0),
                ),
            ],
        )

        errors = validate_illumination_references(general, ill_config)
        assert len(errors) == 1  # One for illumination_channel
        assert "Fluorescence 561nm" in errors[0]


class TestGetIlluminationChannelNames:
    """Tests for get_illumination_channel_names function (schema v1.0)."""

    def test_get_names(self):
        """Test extracting illumination channel names from config."""
        from control.models import get_illumination_channel_names

        config = GeneralChannelConfig(
            version=1.0,
            channels=[
                AcquisitionChannel(
                    name="488 nm",
                    display_color="#00FF00",
                    illumination_settings=IlluminationSettings(
                        illumination_channel="Fluorescence 488nm",
                        intensity=20.0,
                    ),
                    camera_settings=CameraSettings(exposure_time_ms=20.0, gain_mode=10.0),
                ),
                AcquisitionChannel(
                    name="Brightfield",
                    display_color="#FFFFFF",
                    illumination_settings=IlluminationSettings(
                        illumination_channel="BF LED full",
                        intensity=5.0,
                    ),
                    camera_settings=CameraSettings(exposure_time_ms=10.0, gain_mode=5.0),
                ),
            ],
        )

        names = get_illumination_channel_names(config)
        assert "Fluorescence 488nm" in names
        assert "BF LED full" in names
        assert len(names) == 2


class TestFieldValidationConstraints:
    """Tests for Pydantic field validation constraints added in v1.1."""

    def test_display_color_valid_hex(self):
        """Test that valid hex colors are accepted."""
        channel = AcquisitionChannel(
            name="Test",
            display_color="#FF0000",
            illumination_settings=IlluminationSettings(intensity=50.0),
            camera_settings=CameraSettings(exposure_time_ms=10.0, gain_mode=0.0),
        )
        assert channel.display_color == "#FF0000"

    def test_display_color_lowercase_hex_accepted(self):
        """Test that lowercase hex colors are accepted."""
        channel = AcquisitionChannel(
            name="Test",
            display_color="#aabbcc",
            illumination_settings=IlluminationSettings(intensity=50.0),
            camera_settings=CameraSettings(exposure_time_ms=10.0, gain_mode=0.0),
        )
        assert channel.display_color == "#aabbcc"

    def test_display_color_invalid_format_rejected(self):
        """Test that invalid color format is rejected."""
        from pydantic import ValidationError

        with pytest.raises(ValidationError) as exc_info:
            AcquisitionChannel(
                name="Test",
                display_color="FF0000",  # Missing #
                illumination_settings=IlluminationSettings(intensity=50.0),
                camera_settings=CameraSettings(exposure_time_ms=10.0, gain_mode=0.0),
            )
        assert "pattern" in str(exc_info.value).lower() or "string" in str(exc_info.value).lower()

    def test_display_color_short_hex_rejected(self):
        """Test that short hex colors (3 digits) are rejected."""
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            AcquisitionChannel(
                name="Test",
                display_color="#F00",  # Short form not accepted
                illumination_settings=IlluminationSettings(intensity=50.0),
                camera_settings=CameraSettings(exposure_time_ms=10.0, gain_mode=0.0),
            )

    def test_confocal_iris_valid_range(self):
        """Test that iris values in 0-100 range are accepted."""
        from control.models import ConfocalSettings

        settings = ConfocalSettings(
            illumination_iris=50.0,
            emission_iris=75.0,
        )
        assert settings.illumination_iris == 50.0
        assert settings.emission_iris == 75.0

    def test_confocal_iris_boundary_values(self):
        """Test iris accepts boundary values (0 and 100)."""
        from control.models import ConfocalSettings

        settings = ConfocalSettings(
            illumination_iris=0.0,
            emission_iris=100.0,
        )
        assert settings.illumination_iris == 0.0
        assert settings.emission_iris == 100.0

    def test_confocal_iris_out_of_range_rejected(self):
        """Test that iris values outside 0-100 are rejected."""
        from pydantic import ValidationError
        from control.models import ConfocalSettings

        with pytest.raises(ValidationError) as exc_info:
            ConfocalSettings(illumination_iris=150.0)
        assert "less than or equal to 100" in str(exc_info.value)

        with pytest.raises(ValidationError) as exc_info:
            ConfocalSettings(emission_iris=-10.0)
        assert "greater than or equal to 0" in str(exc_info.value)

    def test_illumination_intensity_valid_range(self):
        """Test that intensity in 0-100 range is accepted."""
        settings = IlluminationSettings(intensity=50.0)
        assert settings.intensity == 50.0

    def test_illumination_intensity_out_of_range_rejected(self):
        """Test that intensity outside 0-100 is rejected."""
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            IlluminationSettings(intensity=150.0)

        with pytest.raises(ValidationError):
            IlluminationSettings(intensity=-10.0)

    def test_exposure_time_must_be_positive(self):
        """Test that exposure_time_ms must be > 0."""
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            CameraSettings(exposure_time_ms=0.0, gain_mode=0.0)

        with pytest.raises(ValidationError):
            CameraSettings(exposure_time_ms=-10.0, gain_mode=0.0)

    def test_gain_mode_must_be_non_negative(self):
        """Test that gain_mode must be >= 0."""
        from pydantic import ValidationError

        # Valid: 0 is acceptable
        settings = CameraSettings(exposure_time_ms=10.0, gain_mode=0.0)
        assert settings.gain_mode == 0.0

        # Invalid: negative
        with pytest.raises(ValidationError):
            CameraSettings(exposure_time_ms=10.0, gain_mode=-1.0)


class TestGeneralChannelConfigGroups:
    """Tests for GeneralChannelConfig channel group methods."""

    def test_get_group_by_name_found(self):
        """Test finding a channel group by name."""
        from control.models import ChannelGroup, ChannelGroupEntry, SynchronizationMode

        config = GeneralChannelConfig(
            version=1.0,
            channels=[
                AcquisitionChannel(
                    name="DAPI",
                    display_color="#0000FF",
                    illumination_settings=IlluminationSettings(intensity=20.0),
                    camera_settings=CameraSettings(exposure_time_ms=20.0, gain_mode=0.0),
                ),
                AcquisitionChannel(
                    name="GFP",
                    display_color="#00FF00",
                    illumination_settings=IlluminationSettings(intensity=30.0),
                    camera_settings=CameraSettings(exposure_time_ms=30.0, gain_mode=0.0),
                ),
            ],
            channel_groups=[
                ChannelGroup(
                    name="Nuclear Stain",
                    channels=[
                        ChannelGroupEntry(name="DAPI"),
                    ],
                    synchronization=SynchronizationMode.SEQUENTIAL,
                ),
            ],
        )

        group = config.get_group_by_name("Nuclear Stain")
        assert group is not None
        assert group.name == "Nuclear Stain"
        assert len(group.channels) == 1

    def test_get_group_by_name_not_found(self):
        """Test returning None when group name not found."""
        config = GeneralChannelConfig(
            version=1.0,
            channels=[
                AcquisitionChannel(
                    name="Test",
                    display_color="#FF0000",
                    illumination_settings=IlluminationSettings(intensity=20.0),
                    camera_settings=CameraSettings(exposure_time_ms=20.0, gain_mode=0.0),
                ),
            ],
            channel_groups=[],
        )

        group = config.get_group_by_name("Nonexistent Group")
        assert group is None

    def test_get_group_names(self):
        """Test getting list of all group names."""
        from control.models import ChannelGroup, ChannelGroupEntry

        config = GeneralChannelConfig(
            version=1.0,
            channels=[
                AcquisitionChannel(
                    name="Ch1",
                    display_color="#FF0000",
                    illumination_settings=IlluminationSettings(intensity=20.0),
                    camera_settings=CameraSettings(exposure_time_ms=20.0, gain_mode=0.0),
                ),
                AcquisitionChannel(
                    name="Ch2",
                    display_color="#00FF00",
                    illumination_settings=IlluminationSettings(intensity=30.0),
                    camera_settings=CameraSettings(exposure_time_ms=30.0, gain_mode=0.0),
                ),
            ],
            channel_groups=[
                ChannelGroup(
                    name="Group A",
                    channels=[ChannelGroupEntry(name="Ch1")],
                ),
                ChannelGroup(
                    name="Group B",
                    channels=[ChannelGroupEntry(name="Ch2")],
                ),
            ],
        )

        names = config.get_group_names()
        assert "Group A" in names
        assert "Group B" in names
        assert len(names) == 2


class TestIlluminationChannelValidation:
    """Tests for IlluminationChannel validation constraints."""

    def test_illumination_channel_empty_name_rejected(self):
        """Test that empty illumination channel name is rejected."""
        from pydantic import ValidationError
        from control.models.illumination_config import IlluminationChannel, IlluminationType

        with pytest.raises(ValidationError) as exc_info:
            IlluminationChannel(
                name="",
                type=IlluminationType.EPI_ILLUMINATION,
                controller_port="D1",
            )
        assert "at least 1 character" in str(exc_info.value)

    def test_illumination_channel_invalid_port_rejected(self):
        """Test that invalid controller port is rejected."""
        from pydantic import ValidationError
        from control.models.illumination_config import IlluminationChannel, IlluminationType

        with pytest.raises(ValidationError) as exc_info:
            IlluminationChannel(
                name="Test",
                type=IlluminationType.EPI_ILLUMINATION,
                controller_port="INVALID",  # Should be D1-D8 or USB1-USB8
            )
        assert "pattern" in str(exc_info.value).lower() or "string" in str(exc_info.value).lower()

    def test_illumination_channel_valid_ports(self):
        """Test that valid controller ports are accepted."""
        from control.models.illumination_config import IlluminationChannel, IlluminationType

        # Laser ports
        for port in ["D1", "D2", "D3", "D4", "D5", "D6", "D7", "D8"]:
            channel = IlluminationChannel(
                name=f"Channel {port}",
                type=IlluminationType.EPI_ILLUMINATION,
                controller_port=port,
            )
            assert channel.controller_port == port

        # USB ports
        for port in ["USB1", "USB2", "USB3", "USB4", "USB5", "USB6", "USB7", "USB8"]:
            channel = IlluminationChannel(
                name=f"LED {port}",
                type=IlluminationType.TRANSILLUMINATION,
                controller_port=port,
            )
            assert channel.controller_port == port

    def test_illumination_channel_positive_wavelength(self):
        """Test that wavelength must be positive if provided."""
        from pydantic import ValidationError
        from control.models.illumination_config import IlluminationChannel, IlluminationType

        # Valid: positive wavelength
        channel = IlluminationChannel(
            name="488nm Laser",
            type=IlluminationType.EPI_ILLUMINATION,
            controller_port="D2",
            wavelength_nm=488,
        )
        assert channel.wavelength_nm == 488

        # Invalid: zero wavelength
        with pytest.raises(ValidationError):
            IlluminationChannel(
                name="Invalid",
                type=IlluminationType.EPI_ILLUMINATION,
                controller_port="D2",
                wavelength_nm=0,
            )

        # Invalid: negative wavelength
        with pytest.raises(ValidationError):
            IlluminationChannel(
                name="Invalid",
                type=IlluminationType.EPI_ILLUMINATION,
                controller_port="D2",
                wavelength_nm=-488,
            )

    def test_illumination_channel_excitation_filter_wheel(self):
        """Test illumination channel with excitation filter wheel fields."""
        from control.models.illumination_config import IlluminationChannel, IlluminationType

        channel = IlluminationChannel(
            name="488nm with filter",
            type=IlluminationType.EPI_ILLUMINATION,
            controller_port="D2",
            wavelength_nm=488,
            excitation_filter_wheel="Excitation Filter Wheel",
            excitation_filter_position=2,
        )
        assert channel.excitation_filter_wheel == "Excitation Filter Wheel"
        assert channel.excitation_filter_position == 2

    def test_illumination_channel_excitation_filter_optional(self):
        """Test that excitation filter fields are optional."""
        from control.models.illumination_config import IlluminationChannel, IlluminationType

        channel = IlluminationChannel(
            name="488nm Laser",
            type=IlluminationType.EPI_ILLUMINATION,
            controller_port="D2",
            wavelength_nm=488,
        )
        assert channel.excitation_filter_wheel is None
        assert channel.excitation_filter_position is None

    def test_illumination_channel_excitation_filter_position_must_be_positive(self):
        """Test that excitation filter position must be >= 1."""
        from pydantic import ValidationError
        from control.models.illumination_config import IlluminationChannel, IlluminationType

        with pytest.raises(ValidationError) as exc_info:
            IlluminationChannel(
                name="Invalid",
                type=IlluminationType.EPI_ILLUMINATION,
                controller_port="D2",
                excitation_filter_wheel="Test",
                excitation_filter_position=0,  # Must be >= 1
            )
        assert "greater than or equal to 1" in str(exc_info.value)
