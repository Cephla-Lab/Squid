import pytest
from pydantic import ValidationError

from squid_service.config import ServiceConfig
from squid_service.models import AcquisitionRequest, ExposureRequest, MoveRequest, ZMillimeters


def test_defaults_are_loopback_no_auth():
    cfg = ServiceConfig()
    assert cfg.host == "127.0.0.1"
    assert cfg.port == 8060
    assert cfg.auth_enabled is False


def test_non_loopback_requires_auth_token():
    with pytest.raises(ValidationError):
        ServiceConfig(host="0.0.0.0")
    with pytest.raises(ValidationError):
        ServiceConfig(host="0.0.0.0", auth_enabled=True, auth_token="")
    cfg = ServiceConfig(host="0.0.0.0", auth_enabled=True, auth_token="s3cret")
    assert cfg.auth_enabled


def test_a_token_with_a_character_outside_ascii_is_refused_at_the_start():
    """Programs do not agree on the bytes they send for such a character, and some cannot send it at all: the
    token would let one program in and keep another out."""
    with pytest.raises(ValidationError, match="ASCII"):
        ServiceConfig(auth_enabled=True, auth_token="s3cr\u00e9t")


def test_a_token_that_is_not_in_use_is_not_checked():
    """With authentication off the token is never read: a leftover one must not stop the service."""
    assert ServiceConfig(auth_enabled=False, auth_token="s3cr\u00e9t").auth_enabled is False


def test_a_settings_error_does_not_show_the_token():
    """The error's text goes to the log, and the library's text quotes the end of what it was given: the end of
    the token, when the token came last."""
    with pytest.raises(ValidationError) as refused:
        ServiceConfig(auth_enabled=True, auth_token="a-token-that-is-long-enough-to-be-cut-Z9\u00e9")

    assert "ASCII" in str(refused.value)
    assert "Z9" not in str(refused.value)


def test_a_token_with_a_percent_sign_is_read_as_it_is_written():
    """The settings file's reader takes % for the start of a reference. A token with one stopped the service, and
    the reader's error, which goes to the log, quoted the token from the % on."""
    from configparser import ConfigParser

    import control._def

    config = ConfigParser()
    config.read_string("[CORE_SERVICE]\nauth_enabled = true\nauth_token = abc%def\n")

    assert control._def.read_core_service_settings(config)["CORE_SERVICE_AUTH_TOKEN"] == "abc%def"


def test_a_host_that_needs_a_token_is_named_in_the_refusal():
    """The refusal no longer quotes the settings it was given: a mistyped host must still be seen."""
    with pytest.raises(ValidationError, match="127.0.0.l"):
        ServiceConfig(host="127.0.0.l")


def test_from_def_reads_globals(monkeypatch):
    import control._def

    monkeypatch.setattr(control._def, "CORE_SERVICE_HOST", "127.0.0.1", raising=False)
    monkeypatch.setattr(control._def, "CORE_SERVICE_PORT", 5099, raising=False)
    monkeypatch.setattr(control._def, "CORE_SERVICE_AUTH_ENABLED", False, raising=False)
    monkeypatch.setattr(control._def, "CORE_SERVICE_AUTH_TOKEN", "", raising=False)
    cfg = ServiceConfig.from_def()
    assert cfg.port == 5099


def test_move_request_rejects_extras():
    with pytest.raises(ValidationError):
        MoveRequest(x_mm=1.0)  # old TCP field name must NOT validate silently
    req = MoveRequest(mode="relative", x=1.5)
    assert req.block_until_complete is True


def test_exposure_bounds():
    with pytest.raises(ValidationError):
        ExposureRequest(exposure_ms=0)
    with pytest.raises(ValidationError):
        ExposureRequest(exposure_ms=20000)


def test_acquisition_request_shape():
    req = AcquisitionRequest(yaml_path="/tmp/a.yaml", overrides={"wells": "A1:B2"})
    assert req.overrides.wells == "A1:B2"
    assert req.overrides.output_path is None
    assert req.overrides.sample_format is None


def test_acquisition_request_requires_exactly_one_source():
    with pytest.raises(ValidationError):
        AcquisitionRequest()  # none of method/yaml_path/grid
    with pytest.raises(ValidationError):
        AcquisitionRequest(method="m1", yaml_path="/tmp/a.yaml")  # two sources
    req = AcquisitionRequest(method="spheroid_4ch_20x", autofocus={"reflection": True})
    assert req.method == "spheroid_4ch_20x"
    assert req.autofocus.reflection is True and req.autofocus.contrast is None


def test_grid_spec_validation():
    req = AcquisitionRequest(grid={"wells": "A1:B2", "channels": ["BF LED matrix full"]})
    assert req.grid.nx == 2 and req.grid.wellplate_format == "96 well plate"
    with pytest.raises(ValidationError):
        AcquisitionRequest(grid={"wells": "A1", "channels": []})  # empty channels


def test_z_reference_defaults_to_current():
    req = AcquisitionRequest(yaml_path="/tmp/a.yaml")
    assert req.z_reference == "current"


def test_z_reference_accepts_literals():
    assert AcquisitionRequest(yaml_path="/tmp/a.yaml", z_reference="current").z_reference == "current"
    assert AcquisitionRequest(yaml_path="/tmp/a.yaml", z_reference="autofocus").z_reference == "autofocus"


def test_z_reference_accepts_z_mm_object():
    req = AcquisitionRequest(yaml_path="/tmp/a.yaml", z_reference={"z_mm": 3.2})
    assert isinstance(req.z_reference, ZMillimeters)
    assert req.z_reference.z_mm == 3.2


def test_z_reference_rejects_garbage():
    with pytest.raises(ValidationError):
        AcquisitionRequest(yaml_path="/tmp/a.yaml", z_reference="somewhere")
    with pytest.raises(ValidationError):
        AcquisitionRequest(yaml_path="/tmp/a.yaml", z_reference=3.2)  # bare float, not {"z_mm": ...}
    with pytest.raises(ValidationError):
        # extra keys are forbidden on the strict z_mm model
        AcquisitionRequest(yaml_path="/tmp/a.yaml", z_reference={"z_mm": 3.2, "unit": "mm"})


def _core_service_section(text: str):
    from configparser import ConfigParser

    parser = ConfigParser()
    parser.read_string("[CORE_SERVICE]\n" + text)
    return parser


def test_the_settings_of_the_section_are_read():
    import control._def

    settings = control._def.read_core_service_settings(
        _core_service_section(
            "enabled = false\nhost = 0.0.0.0\nport = 8061\nauth_enabled = true\nauth_token = s3cret\n"
        )
    )
    assert settings == {
        "CORE_SERVICE_ENABLED": False,
        "CORE_SERVICE_HOST": "0.0.0.0",
        "CORE_SERVICE_PORT": 8061,
        "CORE_SERVICE_AUTH_ENABLED": True,
        "CORE_SERVICE_AUTH_TOKEN": "s3cret",
    }


def test_a_setting_that_cannot_be_read_leaves_none_of_the_section_in_use():
    # port = invalid used to stop the reading at the port: auth_enabled = true further down was never read, and
    # the service started on the default port without the token the file asks for.
    import control._def

    with pytest.raises(ValueError, match="port"):
        control._def.read_core_service_settings(
            _core_service_section("port = invalid\nauth_enabled = true\nauth_token = s3cret\n")
        )


def test_the_service_does_not_start_on_settings_that_could_not_be_read(monkeypatch):
    import control._def

    monkeypatch.setattr(
        control._def, "CORE_SERVICE_CONFIG_ERROR", "port: invalid literal for int() with base 10: 'invalid'"
    )
    with pytest.raises(ValueError, match="CORE_SERVICE.*could not be read.*port"):
        ServiceConfig.from_def()


def test_a_grid_names_its_own_wells_and_plate():
    # overrides.wells and overrides.sample_format replace what a file says. A grid has no file: with both given
    # the run used to image the grid's wells and say nothing about the other ones.
    grid = {"wells": "A1", "channels": ["BF LED matrix full"]}
    with pytest.raises(ValidationError, match="grid"):
        AcquisitionRequest(grid=grid, overrides={"wells": "B2"})
    with pytest.raises(ValidationError, match="grid"):
        AcquisitionRequest(grid=grid, overrides={"sample_format": "384 well plate"})
    assert AcquisitionRequest(grid=grid, overrides={"output_path": "/data"}).overrides.output_path == "/data"
