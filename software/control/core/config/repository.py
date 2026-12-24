"""
Centralized configuration repository.

Single source of truth for all config I/O and caching.
Pure Python - NO Qt dependencies.

Organization:
- Generic I/O: save_to_path() for saving any Pydantic model
- Profile Management: profile CRUD operations
- Machine Configs: global hardware configs (illumination, confocal, camera mappings)
- Channel Configs: per-profile acquisition channel settings
- Channel Config Convenience: higher-level helpers (merge, update settings)
- Laser AF Configs: per-profile laser autofocus settings
- Acquisition Output: saving settings to experiment directories
- Cache Management: cache control
"""

import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Type, TypeVar, Union

import yaml
from pydantic import BaseModel, ValidationError

import squid.logging
import control.objectives_config as objectives_config
from control.atomic_file import NotDurableError, write_atomically

from control.models import (
    AcquisitionChannel,
    AcquisitionChannelOverride,
    AcquisitionOutputConfig,
    CameraMappingsConfig,
    CameraRegistryConfig,
    ConfocalConfig,
    FilterWheelDefinition,
    FilterWheelRegistryConfig,
    FilterWheelType,
    GeneralChannelConfig,
    IlluminationChannelConfig,
    IlluminationSettings,
    CameraSettings,
    LaserAFConfig,
    ObjectiveChannelConfig,
    merge_channel_configs,
)
from control.models.hardware_bindings import (
    FilterWheelReference,
    HardwareBindingsConfig,
    FILTER_WHEEL_SOURCE_CONFOCAL,
    FILTER_WHEEL_SOURCE_STANDALONE,
)

logger = squid.logging.get_logger(__name__)

T = TypeVar("T", bound=BaseModel)


class ChannelCopyError(Exception):
    """A channel-settings copy failed; `__cause__` holds why. `leftover` maps each profile whose
    earlier copy could not be removed again to the error, so the caller can name the files still
    in place."""

    def __init__(self, cause: Exception, leftover: Dict[str, OSError]):
        super().__init__(str(cause) or type(cause).__name__)
        self.leftover = leftover


def _set_checked(model: BaseModel, field: str, value: Any) -> None:
    """model.field = value, as loading a file reads it. Raises ValueError for a value that the model refuses.

    The models do not check an assignment. Without this, such a value (an intensity of 101, an exposure of 0) is
    saved, and the saved file can then not be loaded: every channel setting of its objective is lost at the next
    start."""
    try:
        checked = type(model).model_validate({**model.model_dump(), field: value})
    except ValidationError as e:
        problems = "; ".join(f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}" for error in e.errors())
        raise ValueError(f"{value!r} is not allowed ({problems})") from e
    setattr(model, field, getattr(checked, field))


def _objective_channel_from_general(ch: AcquisitionChannel) -> AcquisitionChannel:
    """Build a per-objective channel entry seeded from a general.yaml channel.

    Objective files only carry per-objective settings; channel identity fields
    (illumination_channel, filter wheel/position) stay in general.yaml.
    """
    return AcquisitionChannel(
        name=ch.name,
        display_color=ch.display_color,
        camera=ch.camera,
        camera_settings=CameraSettings(
            exposure_time_ms=ch.camera_settings.exposure_time_ms,
            gain_mode=ch.camera_settings.gain_mode,
            pixel_format=ch.camera_settings.pixel_format,
        ),
        filter_wheel=None,
        filter_position=None,
        z_offset_um=ch.z_offset_um,
        illumination_settings=IlluminationSettings(
            illumination_channel=None,
            intensity=ch.illumination_settings.intensity,
        ),
    )


class ConfigRepository:
    """
    Centralized configuration repository.

    Handles loading, saving, and caching for all Pydantic config models.
    Supports machine configs (global) and profile configs (per-user).

    Directory structure:
        software/
        ├── machine_configs/
        │   ├── illumination_channel_config.yaml
        │   ├── confocal_config.yaml (optional)
        │   ├── camera_mappings.yaml (legacy)
        │   ├── cameras.yaml (v1.1 - camera registry)
        │   └── filter_wheels.yaml (v1.1 - filter wheel registry)
        └── user_profiles/
            └── {profile}/
                ├── channel_configs/
                │   ├── general.yaml (includes channel_groups in v1.1)
                │   └── {objective}.yaml
                └── laser_af_configs/
                    └── {objective}.yaml
    """

    def __init__(self, base_path: Optional[Path] = None):
        """
        Initialize the config repository.

        Args:
            base_path: Base path for configuration files. Defaults to the
                      'software' directory containing this module.
        """
        if base_path is None:
            # Default to software/ directory (4 levels up from this file)
            base_path = Path(__file__).parent.parent.parent.parent
        self.base_path = Path(base_path)
        self.machine_configs_path = self.base_path / "machine_configs"
        self.user_profiles_path = self.base_path / "user_profiles"

        self._current_profile: Optional[str] = None
        self._machine_cache: Dict[str, Any] = {}
        self._profile_cache: Dict[str, Any] = {}
        # Held from reading an objective's channel configuration to saving the changed copy. A change saves the
        # whole file, and changes come from more than one thread (the window's, and each control-server
        # client's): without it, of two changes at the same moment the one saved first is lost.
        self._objective_configs_lock = threading.RLock()

    # ═══════════════════════════════════════════════════════════════════════════
    # GENERIC I/O
    # Methods that work with any Pydantic model
    # ═══════════════════════════════════════════════════════════════════════════

    def save_to_path(self, path: Path, model: BaseModel) -> None:
        """
        Save any Pydantic model to an arbitrary path.

        This is the generic save method - use it when you need to save a model
        to a location outside the standard config directories.

        Args:
            path: Target file path (parent directories created if needed)
            model: Pydantic model to save
        """
        self._save_yaml(path, model)

    # ═══════════════════════════════════════════════════════════════════════════
    # INTERNAL HELPERS
    # ═══════════════════════════════════════════════════════════════════════════

    def _load_yaml(self, path: Path, model_class: Type[T]) -> Optional[T]:
        """
        Load a YAML file and parse it into a Pydantic model.

        Error handling:
        - File not found: return None
        - YAML parse error: log warning, return None
        - Pydantic validation error: log warning, return None
        - Permission error: raise (real problem)
        """
        if not path.exists():
            logger.debug(f"Config file not found: {path}")
            return None

        try:
            with open(path, "r") as f:
                data = yaml.safe_load(f)
            if data is None:
                data = {}
            return model_class(**data)
        except PermissionError:
            logger.error(f"Permission denied reading {path}")
            raise
        except yaml.YAMLError as e:
            logger.warning(f"Failed to parse YAML file {path}: {e}")
            return None
        except ValidationError as e:
            logger.warning(f"Config validation failed for {path}: {e}")
            return None

    def _save_yaml(self, path: Path, model: BaseModel) -> None:
        """
        Save a Pydantic model to a YAML file.

        Creates parent directories if needed.
        Raises on permission or disk errors (after logging).
        """
        try:
            path.parent.mkdir(parents=True, exist_ok=True)

            # Convert model to dict, using mode="json" to ensure Enums are serialized as strings
            # exclude_none=True omits optional fields when None (cleaner YAML files)
            data = model.model_dump(exclude_none=True, mode="json", warnings=False)

            with open(path, "w") as f:
                yaml.dump(data, f, default_flow_style=False, sort_keys=False, allow_unicode=True)
            logger.debug(f"Saved config to {path}")
        except PermissionError:
            logger.error(f"Permission denied writing {path}")
            raise
        except (OSError, yaml.YAMLError) as e:
            logger.error(f"Failed to save config to {path}: {e}")
            raise

    def _get_profile_path(self, profile: Optional[str] = None) -> Path:
        """Get path for a profile, defaulting to current profile."""
        profile = profile or self._current_profile
        if profile is None:
            raise ValueError("No profile set. Call set_profile() first.")
        return self.user_profiles_path / profile

    # ═══════════════════════════════════════════════════════════════════════════
    # PROFILE MANAGEMENT
    # ═══════════════════════════════════════════════════════════════════════════

    @property
    def current_profile(self) -> Optional[str]:
        """Get the current profile name."""
        return self._current_profile

    def set_profile(self, profile: str) -> None:
        """
        Set the current profile. Clears profile cache.

        Args:
            profile: Profile name (directory name under user_profiles/)

        Raises:
            ValueError: If profile doesn't exist
        """
        profile_path = self.user_profiles_path / profile
        if not profile_path.exists():
            raise ValueError(f"Profile '{profile}' does not exist at {profile_path}")

        self._current_profile = profile
        self._profile_cache.clear()
        logger.debug(f"Switched to profile: {profile}")

    def load_profile(self, profile: str, objectives: Optional[List[str]] = None) -> None:
        """
        Load a profile, ensuring default configs exist.

        This is the high-level method for switching profiles that:
        1. Ensures the profile has default configs if needed
        2. Sets the profile as current

        Args:
            profile: Profile name
            objectives: Optional list of objectives for default config generation

        Raises:
            ValueError: If profile doesn't exist
        """
        profile_path = self.user_profiles_path / profile
        if not profile_path.exists():
            raise ValueError(f"Profile '{profile}' does not exist")

        # Ensure default configs exist (lazy import to avoid circular dependency)
        try:
            from control.default_config_generator import ensure_default_configs
            import control._def

            obj_list = objectives or (list(control._def.OBJECTIVES) if hasattr(control._def, "OBJECTIVES") else None)
            include_confocal = getattr(control._def, "ENABLE_SPINNING_DISK_CONFOCAL", False)
            if ensure_default_configs(self, profile, obj_list, include_confocal=include_confocal):
                logger.info(f"Generated default configs for profile '{profile}'")
        except ImportError as e:
            # Expected if running without full dependencies or in test environment
            logger.debug(f"Could not generate default configs (module not available): {e}")
        except FileNotFoundError as e:
            # Expected if illumination config doesn't exist yet
            logger.warning(f"Could not generate default configs (missing required config): {e}")
        except (PermissionError, OSError) as e:
            logger.error(f"Failed to generate default configs (filesystem error): {e}")
        except Exception as e:
            logger.error(f"Unexpected error generating default configs: {e}")

        self.set_profile(profile)

    def get_available_profiles(self) -> List[str]:
        """Get list of available user profiles."""
        if not self.user_profiles_path.exists():
            return []
        return sorted([d.name for d in self.user_profiles_path.iterdir() if d.is_dir() and not d.name.startswith(".")])

    def get_available_objectives(self, profile: Optional[str] = None) -> List[str]:
        """
        Get list of available objectives for a profile.

        Args:
            profile: Profile name. Defaults to current profile.
        """
        profile_path = self._get_profile_path(profile)
        channel_configs_path = profile_path / "channel_configs"
        if not channel_configs_path.exists():
            return []
        objectives = []
        for f in channel_configs_path.iterdir():
            if f.suffix == ".yaml" and f.stem != "general":
                objectives.append(f.stem)
        return sorted(objectives)

    def create_profile(self, name: str) -> None:
        """
        Create a new empty profile with directory structure.

        Args:
            name: Profile name

        Raises:
            ValueError: If profile already exists
        """
        profile_path = self.user_profiles_path / name
        if profile_path.exists():
            raise ValueError(f"Profile '{name}' already exists")

        (profile_path / "channel_configs").mkdir(parents=True)
        (profile_path / "laser_af_configs").mkdir(parents=True)
        logger.info(f"Created profile: {name}")

    def copy_profile(self, source: str, dest: str) -> None:
        """
        Create a new profile by copying all configs from an existing profile.

        Args:
            source: Source profile name to copy from
            dest: Destination profile name to create

        Raises:
            ValueError: If dest profile already exists or source doesn't exist
        """
        import shutil

        source_path = self.user_profiles_path / source
        dest_path = self.user_profiles_path / dest

        if not source_path.exists():
            raise ValueError(f"Source profile '{source}' does not exist")
        if dest_path.exists():
            raise ValueError(f"Profile '{dest}' already exists")

        # Create directory structure
        (dest_path / "channel_configs").mkdir(parents=True)
        (dest_path / "laser_af_configs").mkdir(parents=True)

        # Copy all YAML files from source to dest
        for subdir in ["channel_configs", "laser_af_configs"]:
            source_dir = source_path / subdir
            dest_dir = dest_path / subdir
            if source_dir.exists():
                for yaml_file in source_dir.glob("*.yaml"):
                    shutil.copy2(yaml_file, dest_dir / yaml_file.name)

        logger.info(f"Created profile '{dest}' by copying from '{source}'")

    def profile_exists(self, name: str) -> bool:
        """Check if a profile exists."""
        return (self.user_profiles_path / name).exists()

    def profile_has_configs(self, profile: Optional[str] = None) -> bool:
        """Check if a profile has any configuration files (general.yaml exists)."""
        profile_path = self._get_profile_path(profile)
        general_path = profile_path / "channel_configs" / "general.yaml"
        return general_path.exists()

    def ensure_profile_directories(self, profile: Optional[str] = None) -> None:
        """Create profile directories if they don't exist."""
        profile_path = self._get_profile_path(profile)
        (profile_path / "channel_configs").mkdir(parents=True, exist_ok=True)
        (profile_path / "laser_af_configs").mkdir(parents=True, exist_ok=True)

    def get_profile_path(self, profile: Optional[str] = None) -> Path:
        """Get the path for a user profile (public API)."""
        return self._get_profile_path(profile)

    # ═══════════════════════════════════════════════════════════════════════════
    # MACHINE CONFIGS
    # Global hardware configuration (cached indefinitely)
    # ═══════════════════════════════════════════════════════════════════════════

    def get_illumination_config(self, for_edit: bool = False) -> Optional[IlluminationChannelConfig]:
        """Load illumination channel configuration (cached).

        Args:
            for_edit: When True, return a deep copy safe to mutate. Editors must
                work on a copy and publish through save_illumination_config() so
                unsaved edits never leak into the shared cache.
        """
        cache_key = "illumination"
        if cache_key not in self._machine_cache:
            path = self.machine_configs_path / "illumination_channel_config.yaml"
            self._machine_cache[cache_key] = self._load_yaml(path, IlluminationChannelConfig)
        config = self._machine_cache[cache_key]
        if for_edit and config is not None:
            return config.model_copy(deep=True)
        return config

    def get_confocal_config(self) -> Optional[ConfocalConfig]:
        """
        Load confocal configuration (cached).

        Returns None if confocal_config.yaml doesn't exist (system has no confocal).
        """
        cache_key = "confocal"
        if cache_key not in self._machine_cache:
            path = self.machine_configs_path / "confocal_config.yaml"
            self._machine_cache[cache_key] = self._load_yaml(path, ConfocalConfig)
        return self._machine_cache[cache_key]

    def get_camera_mappings(self) -> Optional[CameraMappingsConfig]:
        """Load camera mappings configuration (cached)."""
        cache_key = "camera_mappings"
        if cache_key not in self._machine_cache:
            path = self.machine_configs_path / "camera_mappings.yaml"
            self._machine_cache[cache_key] = self._load_yaml(path, CameraMappingsConfig)
        return self._machine_cache[cache_key]

    def has_confocal(self) -> bool:
        """Check if system has confocal hardware."""
        return self.get_confocal_config() is not None

    def save_illumination_config(self, config: IlluminationChannelConfig) -> None:
        """Save illumination channel configuration and update cache."""
        path = self.machine_configs_path / "illumination_channel_config.yaml"
        self._save_yaml(path, config)
        self._machine_cache["illumination"] = config

    def update_port_mapping(self, mapping: Dict[str, int]) -> bool:
        """Replace controller_port_mapping and save, leaving channels untouched.

        Read-modify-write on the current cached config, so a mapping edit cannot
        clobber channel edits saved since the caller loaded its snapshot.

        Returns:
            True if saved, False if no illumination config exists.
        """
        config = self.get_illumination_config(for_edit=True)
        if config is None:
            return False
        config.controller_port_mapping = dict(mapping)
        self.save_illumination_config(config)
        return True

    def save_confocal_config(self, config: ConfocalConfig) -> None:
        """Save confocal configuration and update cache."""
        path = self.machine_configs_path / "confocal_config.yaml"
        self._save_yaml(path, config)
        self._machine_cache["confocal"] = config

    def save_camera_mappings(self, config: CameraMappingsConfig) -> None:
        """Save camera mappings configuration and update cache."""
        path = self.machine_configs_path / "camera_mappings.yaml"
        self._save_yaml(path, config)
        self._machine_cache["camera_mappings"] = config

    # ───────────────────────────────────────────────────────────────────────────
    # v1.1 Machine Configs: Camera Registry and Filter Wheels
    # ───────────────────────────────────────────────────────────────────────────

    def get_camera_registry(self) -> Optional[CameraRegistryConfig]:
        """
        Load camera registry configuration (cached).

        Returns None if cameras.yaml doesn't exist (single-camera system or legacy config).
        """
        cache_key = "camera_registry"
        if cache_key not in self._machine_cache:
            path = self.machine_configs_path / "cameras.yaml"
            self._machine_cache[cache_key] = self._load_yaml(path, CameraRegistryConfig)
        return self._machine_cache[cache_key]

    def get_filter_wheel_registry(self) -> Optional[FilterWheelRegistryConfig]:
        """
        Load filter wheel registry configuration (cached).

        Returns None if filter_wheels.yaml doesn't exist.
        """
        cache_key = "filter_wheel_registry"
        if cache_key not in self._machine_cache:
            path = self.machine_configs_path / "filter_wheels.yaml"
            self._machine_cache[cache_key] = self._load_yaml(path, FilterWheelRegistryConfig)
        return self._machine_cache[cache_key]

    def save_camera_registry(self, config: CameraRegistryConfig) -> None:
        """Save camera registry configuration and update cache."""
        path = self.machine_configs_path / "cameras.yaml"
        self._save_yaml(path, config)
        self._machine_cache["camera_registry"] = config

    def save_filter_wheel_registry(self, config: FilterWheelRegistryConfig) -> None:
        """Save filter wheel registry configuration and update cache."""
        path = self.machine_configs_path / "filter_wheels.yaml"
        self._save_yaml(path, config)
        self._machine_cache["filter_wheel_registry"] = config

    def get_objectives_config(self) -> Optional["objectives_config.ObjectivesConfig"]:
        """Load machine_configs/objectives.yaml (None if absent). Not cached: the editor
        is the only caller, and startup reads it through control._def."""
        return objectives_config.load_objectives_config(self.machine_configs_path / "objectives.yaml")

    def save_objectives_config(self, config: "objectives_config.ObjectivesConfig") -> None:
        """Save machine_configs/objectives.yaml. Takes effect after a restart."""
        objectives_config.save_objectives_config(config, self.machine_configs_path / "objectives.yaml")

    def copy_objective_channel_configs(self, source: str, target: str) -> List[str]:
        """Copy channel_configs/<source>.yaml to <target>.yaml in every profile that has the
        source and not the target. Never overwrites, moves or deletes the source. Returns the
        profiles written.

        All or nothing: when a profile fails, the copies this call already made are removed before
        the error is raised. A profile left holding one would be kept by a retry ("never
        overwrite"), so a retry from another source would leave the profiles on different sources.
        Any failure is raised as ChannelCopyError, naming any copy that could not be removed.

        Publishes through write_atomically: a copy that dies partway through (or loses power)
        never leaves a partial or empty file under the final name. A copy whose directory sync
        fails is already in place, so it counts as written."""
        written = []
        try:
            for profile in self.get_available_profiles():
                src = self.objective_channel_config_path(profile, source)
                dst = self.objective_channel_config_path(profile, target)
                if src.exists() and not dst.exists():
                    try:
                        write_atomically(dst, src.read_bytes())
                    except NotDurableError as e:
                        logger.warning(f"copied channel settings, but could not confirm the copy on disk: {e}")
                    written.append(profile)
        except Exception as original_exc:
            leftover = self.remove_objective_channel_configs(target, written)
            raise ChannelCopyError(original_exc, leftover) from original_exc
        finally:
            self._profile_cache.pop(f"objective:{target}", None)
        return written

    def remove_objective_channel_configs(self, target: str, profiles: List[str]) -> Dict[str, OSError]:
        """Remove channel_configs/<target>.yaml from `profiles`. Only for undoing copies that a
        save attempt has just made and that did not exist before it; removing an objective from
        the list deletes no file. Tries every profile; returns those it could not remove it from,
        with the error ({} when all went)."""
        failed = {}
        for profile in profiles:
            path = self.objective_channel_config_path(profile, target)
            try:
                path.unlink(missing_ok=True)
            except OSError as e:
                logger.error(f"Could not remove {path}: {e}")
                failed[profile] = e
        self._profile_cache.pop(f"objective:{target}", None)
        return failed

    def objective_channel_config_path(self, profile: str, objective: str) -> Path:
        """channel_configs/<objective>.yaml in `profile`."""
        return self.user_profiles_path / profile / "channel_configs" / f"{objective}.yaml"

    def get_camera_names(self) -> List[str]:
        """Get list of available camera names from registry."""
        registry = self.get_camera_registry()
        if registry:
            return registry.get_camera_names()
        return []

    def get_filter_wheel_names(self) -> List[str]:
        """Names of every filter wheel the machine declares, standalone and confocal, for UI dropdowns."""
        return [wheel.name for wheel in self.get_filter_wheels() if wheel.name is not None]

    def get_filter_wheels(self) -> List[FilterWheelDefinition]:
        """Every filter wheel from every source, standalone (filter_wheels.yaml) before confocal
        (confocal_config.yaml). Ids and names are only guaranteed unique within one source."""
        return [wheel for wheels in self.get_all_filter_wheels().values() for wheel in wheels]

    def get_filter_wheel_by_name(self, name: str) -> Optional[FilterWheelDefinition]:
        """Find a wheel by its user-facing name across every source; the standalone one wins a tie."""
        matches = [wheel for wheel in self.get_filter_wheels() if wheel.name == name]
        if len(matches) > 1:
            logger.warning(f"Filter wheel name '{name}' is declared in more than one source; using the standalone one")
        return matches[0] if matches else None

    # ───────────────────────────────────────────────────────────────────────────
    # v1.1 Hardware Bindings and Filter Wheel Aggregation
    # ───────────────────────────────────────────────────────────────────────────

    def get_hardware_bindings(self) -> Optional[HardwareBindingsConfig]:
        """
        Load hardware bindings configuration (cached).

        Returns None if hardware_bindings.yaml doesn't exist.
        """
        cache_key = "hardware_bindings"
        if cache_key not in self._machine_cache:
            path = self.machine_configs_path / "hardware_bindings.yaml"
            self._machine_cache[cache_key] = self._load_yaml(path, HardwareBindingsConfig)
        return self._machine_cache[cache_key]

    def save_hardware_bindings(self, config: HardwareBindingsConfig) -> None:
        """Save hardware bindings configuration and update cache."""
        path = self.machine_configs_path / "hardware_bindings.yaml"
        self._save_yaml(path, config)
        self._machine_cache["hardware_bindings"] = config

    def get_all_filter_wheels(self) -> Dict[str, List[FilterWheelDefinition]]:
        """
        Aggregate filter wheels from all sources.

        Returns a dict mapping source name to list of wheels:
        - "standalone": wheels from filter_wheels.yaml
        - "confocal": wheels from confocal_config.yaml

        Each source has its own ID namespace (no global conflicts).
        """
        result: Dict[str, List[FilterWheelDefinition]] = {}

        # Standalone wheels from filter_wheels.yaml
        registry = self.get_filter_wheel_registry()
        if registry and registry.filter_wheels:
            result[FILTER_WHEEL_SOURCE_STANDALONE] = list(registry.filter_wheels)

        # Confocal wheels from confocal_config.yaml
        confocal = self.get_confocal_config()
        if confocal and confocal.filter_wheels:
            result[FILTER_WHEEL_SOURCE_CONFOCAL] = list(confocal.filter_wheels)

        return result

    def get_emission_wheels(self) -> Dict[str, List[FilterWheelDefinition]]:
        """
        Get all emission filter wheels, grouped by source.

        Returns dict: source -> list of emission wheels
        """
        all_wheels = self.get_all_filter_wheels()
        return {
            source: [w for w in wheels if w.type == FilterWheelType.EMISSION]
            for source, wheels in all_wheels.items()
            if any(w.type == FilterWheelType.EMISSION for w in wheels)
        }

    def get_excitation_wheels(self) -> Dict[str, List[FilterWheelDefinition]]:
        """
        Get all excitation filter wheels, grouped by source.

        Returns dict: source -> list of excitation wheels
        """
        all_wheels = self.get_all_filter_wheels()
        return {
            source: [w for w in wheels if w.type == FilterWheelType.EXCITATION]
            for source, wheels in all_wheels.items()
            if any(w.type == FilterWheelType.EXCITATION for w in wheels)
        }

    def resolve_wheel_reference(self, ref: FilterWheelReference) -> Optional[FilterWheelDefinition]:
        """
        Resolve a source-qualified reference to a wheel definition.

        Args:
            ref: FilterWheelReference with source and id/name

        Returns:
            FilterWheelDefinition if found, None otherwise
        """
        all_wheels = self.get_all_filter_wheels()
        source_wheels = all_wheels.get(ref.source.value, [])

        for wheel in source_wheels:
            if ref.id is not None and wheel.id == ref.id:
                return wheel
            if ref.name is not None and wheel.name == ref.name:
                return wheel

        available_info = (
            f"Available in '{ref.source.value}': {[w.name for w in source_wheels]}"
            if source_wheels
            else f"No wheels found in source '{ref.source.value}'"
        )
        logger.warning(
            f"Filter wheel reference not found: {ref}. {available_info}. "
            f"Check that hardware_bindings.yaml references match your "
            f"filter_wheels.yaml or confocal.yaml."
        )
        return None

    def get_effective_emission_wheel(self, camera_id: int) -> Optional[FilterWheelDefinition]:
        """
        Get emission wheel for a camera, using explicit or implicit binding.

        Resolution order:
        1. Explicit binding from hardware_bindings.yaml
        2. Implicit binding: if exactly 1 camera and 1 emission wheel

        For implicit binding, a missing cameras.yaml is treated as a single-camera
        system (legacy/default mode).

        Args:
            camera_id: Camera ID

        Returns:
            FilterWheelDefinition if binding exists, None otherwise
        """
        # Try explicit binding first
        bindings = self.get_hardware_bindings()
        if bindings:
            ref = bindings.get_emission_wheel_ref(camera_id)
            if ref:
                return self.resolve_wheel_reference(ref)
            # Explicit file exists but no binding for this camera
            return None

        # No explicit bindings file - try implicit binding
        emission_wheels = self.get_emission_wheels()
        all_emission = [w for wheels in emission_wheels.values() for w in wheels]

        cameras = self.get_camera_registry()
        # Treat missing cameras.yaml as single-camera system (legacy/default mode)
        camera_count = len(cameras.cameras) if cameras else 1

        # Implicit binding only for single camera + single emission wheel
        if camera_count == 1 and len(all_emission) == 1:
            return all_emission[0]

        return None

    def ensure_machine_configs_directory(self) -> None:
        """Create machine_configs directory if it doesn't exist."""
        self.machine_configs_path.mkdir(parents=True, exist_ok=True)
        (self.machine_configs_path / "intensity_calibrations").mkdir(exist_ok=True)

    # ═══════════════════════════════════════════════════════════════════════════
    # CHANNEL CONFIGS (per-profile)
    # Core CRUD operations for acquisition channel settings
    # ═══════════════════════════════════════════════════════════════════════════

    def get_general_config(self, profile: Optional[str] = None) -> Optional[GeneralChannelConfig]:
        """Load general channel configuration (cached when using current profile)."""
        if profile is None or profile == self._current_profile:
            cache_key = "general"
            if cache_key not in self._profile_cache:
                profile_path = self._get_profile_path()
                path = profile_path / "channel_configs" / "general.yaml"
                self._profile_cache[cache_key] = self._load_yaml(path, GeneralChannelConfig)
            return self._profile_cache[cache_key]
        else:
            # Explicit profile - load directly without caching
            path = self.user_profiles_path / profile / "channel_configs" / "general.yaml"
            return self._load_yaml(path, GeneralChannelConfig)

    def get_objective_config(self, objective: str, profile: Optional[str] = None) -> Optional[ObjectiveChannelConfig]:
        """Load objective-specific channel configuration (cached when using current profile)."""
        if profile is None or profile == self._current_profile:
            cache_key = f"objective:{objective}"
            if cache_key not in self._profile_cache:
                profile_path = self._get_profile_path()
                path = profile_path / "channel_configs" / f"{objective}.yaml"
                self._profile_cache[cache_key] = self._load_yaml(path, ObjectiveChannelConfig)
            return self._profile_cache[cache_key]
        else:
            # Explicit profile - load directly without caching
            path = self.user_profiles_path / profile / "channel_configs" / f"{objective}.yaml"
            return self._load_yaml(path, ObjectiveChannelConfig)

    def save_general_config(self, profile: str, config: GeneralChannelConfig) -> None:
        """Save general channel configuration and update cache if current profile."""
        if profile == self._current_profile:
            profile_path = self._get_profile_path()
            path = profile_path / "channel_configs" / "general.yaml"
            self._save_yaml(path, config)
            self._profile_cache["general"] = config
        else:
            # Different profile - save without caching
            path = self.user_profiles_path / profile / "channel_configs" / "general.yaml"
            self._save_yaml(path, config)

    def save_objective_config(self, profile: str, objective: str, config: ObjectiveChannelConfig) -> None:
        """Save objective-specific channel configuration and update cache if current profile."""
        if profile == self._current_profile:
            profile_path = self._get_profile_path()
            path = profile_path / "channel_configs" / f"{objective}.yaml"
            self._save_yaml(path, config)
            self._profile_cache[f"objective:{objective}"] = config
        else:
            # Different profile - save without caching
            path = self.user_profiles_path / profile / "channel_configs" / f"{objective}.yaml"
            self._save_yaml(path, config)

    def save_general_config_with_sync(self, profile: str, config: GeneralChannelConfig) -> List[str]:
        """
        Save general.yaml and propagate channel list changes to the objective configs.

        Compared to the previous on-disk general.yaml:
        - Channels newly added to general are seeded into each objective file (from
          their general settings), so per-objective edits to them can persist.
        - Objective entries whose channel no longer exists in general are removed,
          so a later channel reusing the name cannot resurrect stale settings.
        - Channels present in both are left untouched: an objective entry the user
          removed to fall back to general defaults is not re-materialized.

        Raises if general.yaml cannot be saved. A failure writing one objective file
        does not interrupt the sync of the others; the list of objectives that failed
        to update is returned (empty on full success).
        """
        # Read the previous general config from disk (not the cache — the caller may
        # have mutated the cached object in place) to diff the channel lists.
        old_general_path = self.user_profiles_path / profile / "channel_configs" / "general.yaml"
        old_general = self._load_yaml(old_general_path, GeneralChannelConfig)
        old_names = {ch.name for ch in old_general.channels} if old_general else set()

        self.save_general_config(profile, config)

        new_by_name = {ch.name: ch for ch in config.channels}
        added_names = [name for name in new_by_name if name not in old_names]

        failed_objectives: List[str] = []
        with self._objective_configs_lock:
            for objective in self.get_available_objectives(profile):
                obj_config = self.get_objective_config(objective, profile)
                if obj_config is None:
                    continue
                existing_names = {ch.name for ch in obj_config.channels}
                removed_names = [name for name in existing_names if name not in new_by_name]
                to_seed = [name for name in added_names if name not in existing_names]
                if not removed_names and not to_seed:
                    continue

                # Mutate a copy so a failed save cannot leave unsaved changes in the cache.
                updated = obj_config.model_copy(deep=True)
                updated.channels = [ch for ch in updated.channels if ch.name in new_by_name]
                updated.channels.extend(_objective_channel_from_general(new_by_name[name]) for name in to_seed)
                try:
                    self.save_objective_config(profile, objective, updated)
                except (OSError, yaml.YAMLError) as e:
                    logger.error(f"Failed to sync channel list to objective '{objective}': {e}")
                    failed_objectives.append(objective)
                    continue
                if to_seed:
                    logger.info(f"Seeded channel(s) into objective '{objective}': " + ", ".join(to_seed))
                if removed_names:
                    logger.info(f"Removed channel(s) from objective '{objective}': " + ", ".join(removed_names))

        return failed_objectives

    # ═══════════════════════════════════════════════════════════════════════════
    # CHANNEL CONFIG CONVENIENCE METHODS
    # Higher-level helpers for common channel config operations
    # ═══════════════════════════════════════════════════════════════════════════

    def get_merged_channels(
        self,
        objective: str,
        profile: Optional[str] = None,
        confocal_mode: bool = False,
    ) -> List[AcquisitionChannel]:
        """
        Get merged acquisition channels for an objective.

        Merges general.yaml with objective.yaml and optionally applies confocal overrides.

        Args:
            objective: Objective name
            profile: Profile name (defaults to current profile)
            confocal_mode: Whether to apply confocal overrides

        Returns:
            List of merged AcquisitionChannel objects
        """
        general_config = self.get_general_config(profile)
        if not general_config:
            return []

        obj_config = self.get_objective_config(objective, profile)

        if obj_config:
            channels = merge_channel_configs(general_config, obj_config)
        else:
            channels = list(general_config.channels)

        if confocal_mode:
            channels = [ch.get_effective_settings(confocal_mode=True) for ch in channels]

        return channels

    def update_channel_setting(
        self,
        objective: str,
        channel_name: str,
        setting: str,
        value: Any,
        profile: Optional[str] = None,
        confocal_mode: bool = False,
    ) -> bool:
        """
        Update a specific setting of a channel configuration and save.

        This is a convenience method that handles the mapping from UI setting names
        to model fields, creates objective configs if needed, and saves automatically.

        Supported settings:
        - "ExposureTime" -> camera_settings.exposure_time_ms
        - "AnalogGain" -> camera_settings.gain_mode
        - "IlluminationIntensity" -> illumination_settings.intensity
        - "IlluminationIris" -> confocal_hardware_settings.illumination_iris
        - "EmissionIris" -> confocal_hardware_settings.emission_iris
        - "ZOffset" -> z_offset_um (top-level channel field)

        Args:
            objective: Objective name
            channel_name: Name of the channel to update
            setting: Setting name (see supported settings above)
            value: New value for the setting
            profile: Profile name (defaults to current profile)
            confocal_mode: If True, write to confocal_override instead of base settings

        Returns:
            True if update was successful, False otherwise

        Raises:
            ValueError: for a value that the setting does not allow (see _set_checked). Nothing is saved.
        """
        with self._objective_configs_lock:
            return self._update_channel_setting(objective, channel_name, setting, value, profile, confocal_mode)

    def _update_channel_setting(
        self,
        objective: str,
        channel_name: str,
        setting: str,
        value: Any,
        profile: Optional[str],
        confocal_mode: bool,
    ) -> bool:
        """update_channel_setting, for a caller that holds the lock: it reads, changes and saves."""
        profile = profile or self._current_profile
        if not profile:
            logger.warning("Cannot update: no profile set")
            return False

        # Setting name to model field mapping
        setting_mapping = {
            "ExposureTime": ("camera", "exposure_time_ms"),
            "AnalogGain": ("camera", "gain_mode"),
            "IlluminationIntensity": ("illumination", "intensity"),
            "IlluminationIris": ("confocal_hw", "illumination_iris"),
            "EmissionIris": ("confocal_hw", "emission_iris"),
            "ZOffset": ("channel", "z_offset_um"),
        }

        if setting not in setting_mapping:
            logger.warning(f"Unknown setting: {setting}")
            return False

        location, field = setting_mapping[setting]

        # Get or create objective config
        obj_config = self.get_objective_config(objective, profile)
        general_config = self.get_general_config(profile)

        if obj_config is not None:
            # Mutate a copy so a failed save cannot leave unsaved changes in the cache;
            # save_objective_config re-caches the copy on success.
            obj_config = obj_config.model_copy(deep=True)

        if obj_config is None:
            if general_config is None:
                logger.warning("No general config to create objective config from")
                return False
            # Create objective config from general config (v1.1 schema)
            obj_config = ObjectiveChannelConfig(
                version=1.1,
                channels=[_objective_channel_from_general(ch) for ch in general_config.channels],
            )

        # Find the channel
        acq_channel = obj_config.get_channel_by_name(channel_name)
        if not acq_channel:
            # Channel exists in general.yaml but not in this objective config (e.g. it was
            # added via the channel configurator after the objective file was created).
            # Seed it from general so the edit persists instead of being dropped.
            gen_channel = general_config.get_channel_by_name(channel_name) if general_config else None
            if gen_channel is None:
                logger.warning(f"Channel '{channel_name}' not found in objective or general config")
                return False
            acq_channel = _objective_channel_from_general(gen_channel)
            obj_config.channels.append(acq_channel)

        # Iris settings go to confocal_hardware_settings (applies in both modes)
        if location == "confocal_hw":
            if acq_channel.confocal_hardware_settings is None:
                from control.default_config_generator import build_confocal_settings_from_config

                acq_channel.confocal_hardware_settings = build_confocal_settings_from_config(self.get_confocal_config())
            _set_checked(acq_channel.confocal_hardware_settings, field, value)
        elif location == "channel":
            # Top-level channel field — single value regardless of confocal_mode
            _set_checked(acq_channel, field, value)
        elif confocal_mode:
            # Write to confocal_override — create it if it doesn't exist
            if acq_channel.confocal_override is None:
                # Also create confocal_hardware_settings if missing
                if acq_channel.confocal_hardware_settings is None:
                    from control.default_config_generator import build_confocal_settings_from_config

                    acq_channel.confocal_hardware_settings = build_confocal_settings_from_config(
                        self.get_confocal_config()
                    )
                acq_channel.confocal_override = AcquisitionChannelOverride(
                    camera_settings=acq_channel.camera_settings.model_copy(),
                    illumination_settings=IlluminationSettings(
                        intensity=acq_channel.illumination_settings.intensity,
                    ),
                )

            if location == "camera":
                if acq_channel.confocal_override.camera_settings is None:
                    acq_channel.confocal_override.camera_settings = acq_channel.camera_settings.model_copy()
                _set_checked(acq_channel.confocal_override.camera_settings, field, value)
            elif location == "illumination":
                if acq_channel.confocal_override.illumination_settings is None:
                    acq_channel.confocal_override.illumination_settings = IlluminationSettings(
                        intensity=acq_channel.illumination_settings.intensity,
                    )
                _set_checked(acq_channel.confocal_override.illumination_settings, field, value)
        else:
            # Write to base settings (existing behavior)
            if location == "camera":
                _set_checked(acq_channel.camera_settings, field, value)
            elif location == "illumination":
                _set_checked(acq_channel.illumination_settings, field, value)

        # Save
        self.save_objective_config(profile, objective, obj_config)

        # Update cache if current profile
        effective_profile = profile if profile else self._current_profile
        if effective_profile == self._current_profile:
            self._profile_cache[f"objective:{objective}"] = obj_config

        return True

    # ═══════════════════════════════════════════════════════════════════════════
    # LASER AF CONFIGS (per-profile)
    # Laser autofocus settings per objective
    # ═══════════════════════════════════════════════════════════════════════════

    def get_laser_af_config(self, objective: str, profile: Optional[str] = None) -> Optional[LaserAFConfig]:
        """Load laser AF configuration for an objective (cached when using current profile)."""
        if profile is None or profile == self._current_profile:
            cache_key = f"laser_af:{objective}"
            if cache_key not in self._profile_cache:
                profile_path = self._get_profile_path()
                path = profile_path / "laser_af_configs" / f"{objective}.yaml"
                self._profile_cache[cache_key] = self._load_yaml(path, LaserAFConfig)
            return self._profile_cache[cache_key]
        else:
            # Explicit profile - load directly without caching
            path = self.user_profiles_path / profile / "laser_af_configs" / f"{objective}.yaml"
            return self._load_yaml(path, LaserAFConfig)

    def save_laser_af_config(self, profile: str, objective: str, config: LaserAFConfig) -> None:
        """Save laser AF configuration and update cache if current profile."""
        if profile == self._current_profile:
            profile_path = self._get_profile_path()
            path = profile_path / "laser_af_configs" / f"{objective}.yaml"
            self._save_yaml(path, config)
            self._profile_cache[f"laser_af:{objective}"] = config
        else:
            # Different profile - save without caching
            path = self.user_profiles_path / profile / "laser_af_configs" / f"{objective}.yaml"
            self._save_yaml(path, config)

    # ═══════════════════════════════════════════════════════════════════════════
    # ACQUISITION OUTPUT
    # Saving acquisition settings to experiment directories
    # ═══════════════════════════════════════════════════════════════════════════

    def save_acquisition_output(
        self,
        output_dir: Union[Path, str],
        objective: str,
        channels: List[AcquisitionChannel],
        confocal_mode: bool = False,
    ) -> None:
        """
        Save acquisition settings to an experiment output directory.

        Creates acquisition_channels.yaml in the output directory to record
        what settings were used during acquisition. This is separate from
        profile configs - it's a snapshot of settings used for a specific run.

        Args:
            output_dir: Experiment output directory
            objective: Objective used for acquisition
            channels: List of acquisition channels used
            confocal_mode: Whether confocal mode was active
        """
        output_config = AcquisitionOutputConfig(
            objective=objective,
            confocal_mode=confocal_mode,
            channels=channels,
        )
        output_path = Path(output_dir) / "acquisition_channels.yaml"
        self._save_yaml(output_path, output_config)

    # ═══════════════════════════════════════════════════════════════════════════
    # CACHE MANAGEMENT
    # ═══════════════════════════════════════════════════════════════════════════

    def clear_profile_cache(self) -> None:
        """Clear profile cache (called on profile switch)."""
        self._profile_cache.clear()

    def clear_all_cache(self) -> None:
        """Clear all caches (rarely needed)."""
        self._machine_cache.clear()
        self._profile_cache.clear()
