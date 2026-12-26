"""Service configuration, sourced from control._def (INI-backed)."""

import ipaddress

from pydantic import BaseModel, ConfigDict, model_validator


def is_loopback(host: str) -> bool:
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class ServiceConfig(BaseModel):
    # A refusal's text goes to the log: without this it quotes the end of what was given, the token's end with it.
    model_config = ConfigDict(hide_input_in_errors=True)

    host: str = "127.0.0.1"
    port: int = 8060
    auth_enabled: bool = False
    auth_token: str = ""
    methods_dir: str = "machine_configs/acquisition_methods"
    # Per-request limits (spec §2.2)
    max_body_bytes: int = 1024 * 1024
    request_timeout_s: float = 30.0  # for a request's body to arrive, once its headers are in
    max_connections: int = 32  # requests answered at one time, open event streams among them

    @model_validator(mode="after")
    def _require_auth_off_loopback(self) -> "ServiceConfig":
        # Deviation from spec §2.3 (auth default-on), documented in the design doc:
        # loopback binds may run without auth; anything else requires a bearer token.
        if not is_loopback(self.host):
            if not self.auth_enabled or not self.auth_token:
                raise ValueError(
                    f"CORE_SERVICE bound to a non-loopback host ({self.host!r}) requires auth_enabled=true "
                    "and a non-empty auth_token"
                )
        if self.auth_enabled and not self.auth_token:
            raise ValueError("auth_enabled requires a non-empty auth_token")
        if self.auth_enabled and not self.auth_token.isascii():
            # Programs do not agree on the bytes they send for another character (curl sends UTF-8, Python's
            # http.client latin-1, httpx refuses the header): such a token lets one program in and not another.
            raise ValueError("auth_token must be made of ASCII characters only")
        return self

    @classmethod
    def from_def(cls) -> "ServiceConfig":
        import control._def

        if control._def.CORE_SERVICE_CONFIG_ERROR:
            raise ValueError(
                f"The [CORE_SERVICE] settings could not be read ({control._def.CORE_SERVICE_CONFIG_ERROR}); "
                "the service does not start on settings it has read in part"
            )
        return cls(
            host=getattr(control._def, "CORE_SERVICE_HOST", "127.0.0.1"),
            port=getattr(control._def, "CORE_SERVICE_PORT", 8060),
            auth_enabled=getattr(control._def, "CORE_SERVICE_AUTH_ENABLED", False),
            auth_token=getattr(control._def, "CORE_SERVICE_AUTH_TOKEN", ""),
            methods_dir=getattr(control._def, "CORE_SERVICE_METHODS_DIR", "machine_configs/acquisition_methods"),
        )
