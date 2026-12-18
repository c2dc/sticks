"""Backend configuration.

Design goals for this task (1.1):

* Every value comes from environment variables (``STICKS_*``) with sane
  defaults, including the Caldera URL and the API key used as the ``KEY`` header.
* The project standardizes on **PostgreSQL only** (no SQLite). The default
  ``database_url`` points at the containerized Postgres published on
  ``localhost:5432`` (service ``sticks-postgres``), so native host dev works
  out of the box. Override with ``STICKS_DATABASE_URL`` for other
  environments; the compose ``backend`` service sets it to ``postgres:5432``.

All settings read the single repository-root ``.env`` (not a backend-local
file), resolved by absolute path so the result does not depend on the
process's current working directory (mirrors
:func:`app.services.ai.config._root_env_file`).
"""

from __future__ import annotations

import ipaddress
import re
from functools import lru_cache
from pathlib import Path

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Legacy lab subnets: fixed constants (not settings), kept in the overlap check
# until task 17.3 removes them (Req. 19.13).
LEGACY_SUBNETS: tuple[ipaddress.IPv4Network, ...] = (
    ipaddress.IPv4Network("192.168.20.0/24"),
    ipaddress.IPv4Network("192.168.30.0/24"),
)

# RFC 1918 private ranges. ``is_private`` is wider (loopback, link-local, ...), so
# the ranges are listed explicitly.
_RFC1918 = tuple(
    ipaddress.IPv4Network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)

# Numeric settings that must be strictly positive (Req. 19.2).
_POSITIVE_NUMERIC_SETTINGS = (
    "target_image_keep_last",
    "target_image_keep_days",
    "safety_snapshot_timeout_seconds",
    "image_introspection_timeout_seconds",
    "target_pids_limit",
    "max_allocation_attempts",
    "preparation_max_file_bytes",
    "preparation_max_candidates",
    "preparation_build_timeout_seconds",
    "preparation_port_wait_timeout_seconds",
    "max_target_networks_per_run",
    "image_port_enrichment_max_per_run",
    "image_port_enrichment_timeout_seconds",
)


def _env_name(setting: str) -> str:
    """Environment variable name of a setting, used in startup error messages."""
    return f"STICKS_{setting.upper()}"


def _is_rfc1918(network: ipaddress.IPv4Network) -> bool:
    return any(network.subnet_of(private) for private in _RFC1918)


def _parse_network(setting: str, value: str) -> ipaddress.IPv4Network:
    try:
        # strict=True rejects host bits set (e.g. 10.0.0.1/24).
        return ipaddress.IPv4Network(value, strict=True)
    except ValueError as exc:
        raise ValueError(f"{_env_name(setting)} is not a valid IPv4 network: {value!r}") from exc


def _parse_lab_subnet(setting: str, value: str) -> ipaddress.IPv4Network:
    network = _parse_network(setting, value)
    if not _is_rfc1918(network) or not 16 <= network.prefixlen <= 29:
        raise ValueError(
            f"{_env_name(setting)} must be a private RFC 1918 IPv4 network with a prefix "
            f"from /16 to /29, got {value!r}"
        )
    return network


def _parse_pool(setting: str, value: str, max_networks: int) -> ipaddress.IPv4Network:
    network = _parse_network(setting, value)
    if not _is_rfc1918(network) or network.prefixlen > 24:
        raise ValueError(
            f"{_env_name(setting)} must be a private RFC 1918 IPv4 network with a prefix "
            f"of at most /24, got {value!r}"
        )
    available = 2 ** (24 - network.prefixlen)
    if available < max_networks:
        raise ValueError(
            f"{_env_name(setting)} {value} holds {available} /24 subnets, fewer than "
            f"{_env_name('max_target_networks_per_run')}={max_networks}"
        )
    return network


def _parse_attacker_ip(
    setting: str, value: str, plane: ipaddress.IPv4Network
) -> ipaddress.IPv4Address:
    try:
        address = ipaddress.IPv4Address(value)
    except ValueError as exc:
        raise ValueError(f"{_env_name(setting)} is not a valid IPv4 address: {value!r}") from exc
    if address not in plane:
        raise ValueError(
            f"{_env_name(setting)} {value} is not inside {_env_name('attacker_plane_subnet')} "
            f"{plane}"
        )
    gateway = plane.network_address + 1
    if address in (plane.network_address, plane.broadcast_address, gateway):
        raise ValueError(
            f"{_env_name(setting)} {value} must not be the network, broadcast or gateway "
            f"(first host) address of {plane}"
        )
    return address


def _clamp(value: float, lower: float, upper: float) -> float:
    """Clamp ``value`` into the inclusive range ``[lower, upper]``."""
    return max(lower, min(value, upper))


def _root_env_file() -> str:
    """Resolve the repository-root ``.env`` path, independent of the process CWD.

    apps/backend/app/core/config.py -> <repo-root>/.env
    (parents: [core] [app] [backend] [apps] [repo-root])
    """
    return str(Path(__file__).resolve().parents[4] / ".env")


class Settings(BaseSettings):
    """Backend settings.

    All values are overridable through ``STICKS_*`` environment variables, read
    from the single repository-root ``.env``.
    """

    model_config = SettingsConfigDict(
        env_prefix="STICKS_",
        env_file=_root_env_file(),
        extra="ignore",
    )

    app_name: str = "Pipeline_UI Backend"
    environment: str = "development"

    # PostgreSQL is the ONLY database the project uses. Native dev points at the
    # containerized Postgres published on localhost:5432 (service
    # sticks-postgres). Override with STICKS_DATABASE_URL in other
    # environments; the compose `backend` service overrides the host to
    # `postgres:5432`.
    database_url: str = "postgresql+psycopg://pipeline_ui:pipeline_ui@localhost:5432/pipeline_ui"

    # Caldera C2 connection. Override with STICKS_CALDERA_URL /
    # STICKS_CALDERA_KEY (the compose lab publishes Caldera on 8888). The
    # key is sent as the ``KEY`` header of the Caldera v2 API (red API key).
    caldera_url: str = "http://localhost:8888"
    caldera_key: str = "ADMIN123"

    # ---- the execution phase operation collection settings (Req. 3.1) --------------------

    # Seconds between polls while collecting an Operation's state. The runner
    # clamps the effective interval to the inclusive range 1..10 where the value
    # is consumed (see ``operation_poll_interval_clamped``). Default: 2.0s.
    operation_poll_interval_seconds: float = 2.0

    # Total collection timeout (seconds) counted from the start of the Operation.
    # When no terminal state is observed within this budget the runner marks the
    # Operation ``INCOMPLETE_TIMEOUT`` and preserves partial results (Req. 3.2).
    # The default is configurable via STICKS_OPERATION_COLLECTION_TIMEOUT_SECONDS.
    operation_collection_timeout_seconds: float = 600.0

    # Maximum interval (seconds) between periodic isolation re-checks performed by
    # the runner **during** execution (Req. 6.3): the containment gate is
    # re-verified at least this often while the Operation runs. The requirement
    # caps the interval at 30s, so the value is clamped to the inclusive range
    # 0..30 where it is consumed (see ``isolation_recheck_interval_clamped``).
    # Default: 30.0s (the requirement's maximum).
    isolation_recheck_interval_seconds: float = 30.0

    # Directory holding the original STIX bundles as ``<sha256>.json``. Defaults
    # to ``apps/backend/data/stix_bundles`` (git-ignored). Override with
    # STICKS_STIX_BUNDLE_DIR.
    stix_bundle_dir: Path = Path(__file__).resolve().parents[2] / "data" / "stix_bundles"

    # Information-gap router: maximum number of phase-to-phase hops per run
    # (STICKS_ROUTING_BUDGET). Mirrors the loop guard ``max_iterations``.
    routing_budget: int = 3

    # ---- dynamic target provisioning settings (Requirement 19) ---------------------

    # Image retention: keep the newest N target images and those younger than
    # D days (Decision E). Pruning can be disabled or limited to a manual run.
    target_image_keep_last: int = 10
    target_image_keep_days: int = 14
    target_image_prune_enabled: bool = True
    target_image_prune_on_startup: bool = True

    # Timeouts in seconds for the Safety_Gate snapshot and image introspection.
    safety_snapshot_timeout_seconds: int = 10
    image_introspection_timeout_seconds: int = 60

    # Resource limits applied to every dynamic target container. The memory limit
    # uses the Docker syntax: a positive integer with an optional b/k/m/g suffix.
    target_memory_limit: str = "1g"
    target_pids_limit: int = 512

    # Allocation and preparation limits.
    max_allocation_attempts: int = 5
    preparation_max_file_bytes: int = 65536
    preparation_max_candidates: int = 3
    # Wall-clock limit of the Prepared_Image build, and of a start_service port wait.
    preparation_build_timeout_seconds: int = 1800
    preparation_port_wait_timeout_seconds: int = 60

    # Network planning (Decisions I and C-RANGE).
    target_network_subnet_pool: str = "172.20.0.0/16"
    max_target_networks_per_run: int = 4
    network_plan_proposer_enabled: bool = True

    # Lab_Range_Settings: the same variables are read by docker compose through
    # ``--env-file <repo-root>/.env``. Changing one needs ``docker compose down``.
    attacker_plane_subnet: str = "192.168.10.0/24"
    caldera_attacker_ip: str = "192.168.10.10"
    kali_attacker_ip: str = "192.168.10.20"
    caldera_mgmt_subnet: str = "192.168.40.0/24"

    # ---- image catalog port enrichment settings (Requirement 11) ------------------

    # Reads the exposed ports of catalog images from the registry. Limits per run
    # and the timeout (seconds) of each registry request.
    image_port_enrichment_enabled: bool = True
    image_port_enrichment_max_per_run: int = 40
    image_port_enrichment_timeout_seconds: int = 10
    # Applies the committed port seed (ops/database/seeds/image_catalog_ports.json) to
    # pending rows before the curated map and the registry backfill.
    image_port_seed_enabled: bool = True

    # Optional Docker Hub credentials; they raise the registry rate limit. Both or
    # neither must be set. The token is a secret: its string form is masked.
    docker_hub_username: str | None = None
    docker_hub_token: SecretStr | None = None

    @model_validator(mode="after")
    def _validate_docker_hub_credentials(self) -> Settings:
        """Fail at startup when only one Docker Hub credential is set (Req. 11.3)."""
        has_username = bool(self.docker_hub_username)
        has_token = bool(self.docker_hub_token and self.docker_hub_token.get_secret_value())
        if has_username != has_token:
            raise ValueError(
                f"{_env_name('docker_hub_username')} and {_env_name('docker_hub_token')} "
                "must be set together: only one of them is set"
            )
        return self

    @model_validator(mode="after")
    def _validate_lab_settings(self) -> Settings:
        """Fail at startup, naming the setting, on any invalid value (Req. 19.2-19.7)."""
        for name in _POSITIVE_NUMERIC_SETTINGS:
            if getattr(self, name) <= 0:
                raise ValueError(
                    f"{_env_name(name)} must be a positive integer, got {getattr(self, name)}"
                )
        if not re.fullmatch(r"[1-9]\d*[bkmgBKMG]?", self.target_memory_limit):
            raise ValueError(
                f"{_env_name('target_memory_limit')} must be a positive integer with an "
                f"optional b, k, m or g suffix, got {self.target_memory_limit!r}"
            )

        plane = _parse_lab_subnet("attacker_plane_subnet", self.attacker_plane_subnet)
        mgmt = _parse_lab_subnet("caldera_mgmt_subnet", self.caldera_mgmt_subnet)
        pool = _parse_pool(
            "target_network_subnet_pool",
            self.target_network_subnet_pool,
            self.max_target_networks_per_run,
        )

        caldera_ip = _parse_attacker_ip("caldera_attacker_ip", self.caldera_attacker_ip, plane)
        kali_ip = _parse_attacker_ip("kali_attacker_ip", self.kali_attacker_ip, plane)
        if caldera_ip == kali_ip:
            raise ValueError(
                f"{_env_name('kali_attacker_ip')} must differ from "
                f"{_env_name('caldera_attacker_ip')} (both are {kali_ip})"
            )

        ranges: list[tuple[str, ipaddress.IPv4Network]] = [
            (f"{_env_name('target_network_subnet_pool')} {pool}", pool),
            (f"{_env_name('attacker_plane_subnet')} {plane}", plane),
            (f"{_env_name('caldera_mgmt_subnet')} {mgmt}", mgmt),
            *(
                (f"legacy subnet {legacy} (fixed, not a setting)", legacy)
                for legacy in LEGACY_SUBNETS
            ),
        ]
        for i, (label_a, net_a) in enumerate(ranges):
            for label_b, net_b in ranges[i + 1 :]:
                if net_a.overlaps(net_b):
                    raise ValueError(f"lab ranges overlap: {label_a} overlaps {label_b}")
        return self

    @property
    def operation_poll_interval_clamped(self) -> float:
        """Poll interval clamped to the inclusive range 1..10 seconds (Req. 3.1).

        The raw ``operation_poll_interval_seconds`` may be configured to any
        value; consumers (the ``OperationRunner`` collection loop) must use the
        clamped value so the effective interval between polls is always
        ``clamp(value, 1, 10)``.
        """
        return _clamp(self.operation_poll_interval_seconds, 1.0, 10.0)

    @property
    def isolation_recheck_interval_clamped(self) -> float:
        """Isolation re-check interval clamped to 0..30 seconds (Req. 6.3).

        The runner re-verifies container isolation during execution at least
        every ``isolation_recheck_interval`` seconds; the requirement caps the
        interval at 30s, so consumers use the clamped value to guarantee the
        effective re-check interval never exceeds 30 seconds.
        """
        return _clamp(self.isolation_recheck_interval_seconds, 0.0, 30.0)

    @property
    def caldera_headers(self) -> dict[str, str]:
        """Default headers for talking to the Caldera v2 API."""
        return {"KEY": self.caldera_key}


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return a cached Settings instance (used as a FastAPI dependency)."""
    return Settings()
