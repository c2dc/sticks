"""Lab topology constants, name builders, lease value types and the drift comparison.

The only fixed network is the attacker plane. Its ranges come from the
Lab_Range_Settings (``STICKS_ATTACKER_PLANE_SUBNET`` and friends). Target-side
networks are not constants: each Run leases them from ``TARGET_NETWORK_POOL``.

Everything here is pure: it reads settings once at import and never touches
Docker or the database.
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from app.core.config import get_settings

_settings = get_settings()

# --- The only fixed network: the attacker plane ---------------------------------------------
ATTACKER_PLANE_NETWORK = "sticks-caldera-kali-network"  # compose key caldera-kali-network
CALDERA_MGMT_NETWORK = "sticks-caldera-mgmt-network"  # compose key caldera-mgmt-network

ATTACKER_PLANE_SUBNET: ipaddress.IPv4Network = ipaddress.IPv4Network(
    str(_settings.attacker_plane_subnet)
)
CALDERA_MGMT_SUBNET: ipaddress.IPv4Network = ipaddress.IPv4Network(
    str(_settings.caldera_mgmt_subnet)
)
# Fixed on purpose; deleted together with the legacy compose networks by task 17.3.
LEGACY_SUBNETS: frozenset[ipaddress.IPv4Network] = frozenset(
    {ipaddress.IPv4Network("192.168.20.0/24"), ipaddress.IPv4Network("192.168.30.0/24")}
)


@dataclass(frozen=True)
class AttackerHost:
    name: str  # "caldera" | "kali"
    container: str  # "sticks-caldera-attacker" | "sticks-kali-attacker"
    plane_ip: str  # address on ATTACKER_PLANE_SUBNET
    target_side_host: int | None  # host octet on attacker-reachable Target_Networks; None = never attached


FIXED_ATTACKERS: tuple[AttackerHost, ...] = (
    AttackerHost(
        name="caldera",
        container="sticks-caldera-attacker",
        plane_ip=str(_settings.caldera_attacker_ip),
        target_side_host=None,
    ),
    AttackerHost(
        name="kali",
        container="sticks-kali-attacker",
        plane_ip=str(_settings.kali_attacker_ip),
        target_side_host=20,
    ),
)

# --- Target-side networks: only the rules that shape them are constants ---------------------
TARGET_NETWORK_POOL: ipaddress.IPv4Network = ipaddress.IPv4Network(
    str(_settings.target_network_subnet_pool)
)
RESERVED_SUBNETS: frozenset[ipaddress.IPv4Network] = frozenset(
    {ATTACKER_PLANE_SUBNET, CALDERA_MGMT_SUBNET, *LEGACY_SUBNETS}
)
TARGET_NETWORK_PREFIX = 24  # the only allowed prefix length of a target network (rule V11)
GATEWAY_HOST = 1  # .1 of each leased /24
TARGET_HOSTS = range(100, 200)  # Target_Pool inside each leased /24
NETWORK_KEY_RE = r"^[a-z][a-z0-9_]{0,15}$"

PROTECTED_VOLUMES: frozenset[str] = frozenset(
    {
        "sticks-postgres-data",
        "sticks-frontend-node-modules",
        "sticks-frontend-root-node-modules",
    }
)


def target_network_name(run_id: int, network_key: str) -> str:
    """Name of a per-Run Target_Network: ``sticks-net-r<run_id>-<network_key>``."""
    return f"sticks-net-r{run_id}-{network_key}"


def egress_network_name(run_id: int) -> str:
    """Name of the per-Run Egress_Network: ``sticks-egress-r<run_id>``."""
    return f"sticks-egress-r{run_id}"


def target_container_name(run_id: int, role_key: str) -> str:
    """Name of a Target_Container: ``sticks-target-r<run_id>-<role_key>``."""
    return f"sticks-target-r{run_id}-{role_key}"


# --- Static attacker address lookup -----------------------------------------------------------
# ip -> short attacker name ("caldera" | "kali").
ATTACKER_STATIC_IPS: dict[str, str] = {host.plane_ip: host.name for host in FIXED_ATTACKERS}


class AddressResolver(Protocol):
    """Maps an IPv4 literal to the lab host name that owns it, or ``None``."""

    def container_for_ip(self, address: str) -> str | None: ...


class StaticAttackerResolver:
    """Resolver that answers only for the Fixed_Attackers."""

    def container_for_ip(self, address: str) -> str | None:
        return ATTACKER_STATIC_IPS.get(address)


# --- Lease value types (shared by egress.py and the gate; no allocator imports) ---------------
class LeaseState(StrEnum):
    ACTIVE = "active"
    RELEASED = "released"
    QUARANTINED = "quarantined"


@dataclass(frozen=True)
class NetworkLease:
    id: int
    run_id: int
    network_key: str
    network_name: str  # sticks-net-r<run_id>-<network_key>
    subnet: ipaddress.IPv4Network  # a /24 inside TARGET_NETWORK_POOL
    gateway: str  # .1
    state: LeaseState
    plan_source: str  # "agent" | "rules"
    hint_cidr: ipaddress.IPv4Network | None  # validated CIDR the agent proposed, if any
    hint_honored: bool | None  # None without a hint


@dataclass(frozen=True)
class AddressLease:
    id: int
    run_id: int
    role_key: str
    network_key: str  # the planner network this address belongs to
    subnet: ipaddress.IPv4Network
    ip: str
    state: LeaseState


# --- Drift between the Lab_Range_Settings and the live Docker objects -------------------------
@dataclass(frozen=True)
class LiveLabConfig:
    """Live values read through ``DockerEngineQuery``. ``None`` means "does not exist"."""

    attacker_plane_subnet: str | None = None
    caldera_mgmt_subnet: str | None = None
    caldera_attacker_ip: str | None = None  # address of caldera-attacker on the attacker plane
    kali_attacker_ip: str | None = None  # address of kali-attacker on the attacker plane


@dataclass(frozen=True)
class LabConfigDrift:
    setting: str  # environment variable name, for example "STICKS_ATTACKER_PLANE_SUBNET"
    configured: str
    live: str


def _same_network(configured: ipaddress.IPv4Network, live: str) -> bool:
    try:
        return ipaddress.ip_network(live, strict=False) == configured
    except ValueError:
        return False


def _same_address(configured: str, live: str) -> bool:
    try:
        return ipaddress.ip_address(live) == ipaddress.ip_address(configured)
    except ValueError:
        return False


def diff_lab_config(live: LiveLabConfig) -> list[LabConfigDrift]:
    """Return one drift per difference between the settings and the live values.

    A network or container that does not exist (``None``) is not a difference.
    """
    drifts: list[LabConfigDrift] = []
    subnet_checks = (
        ("STICKS_ATTACKER_PLANE_SUBNET", ATTACKER_PLANE_SUBNET, live.attacker_plane_subnet),
        ("STICKS_CALDERA_MGMT_SUBNET", CALDERA_MGMT_SUBNET, live.caldera_mgmt_subnet),
    )
    for setting, configured_net, live_net in subnet_checks:
        if live_net is not None and not _same_network(configured_net, live_net):
            drifts.append(LabConfigDrift(setting, str(configured_net), live_net))

    by_name = {host.name: host for host in FIXED_ATTACKERS}
    address_checks = (
        ("STICKS_CALDERA_ATTACKER_IP", by_name["caldera"].plane_ip, live.caldera_attacker_ip),
        ("STICKS_KALI_ATTACKER_IP", by_name["kali"].plane_ip, live.kali_attacker_ip),
    )
    for setting, configured_ip, live_ip in address_checks:
        if live_ip is not None and not _same_address(configured_ip, live_ip):
            drifts.append(LabConfigDrift(setting, configured_ip, live_ip))
    return drifts
