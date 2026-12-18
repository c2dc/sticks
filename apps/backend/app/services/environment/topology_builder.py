"""Pure construction of the lab topology (the environment phase, Provisioning).

This module holds the typed models (``HostView``/``NetworkView``/``TopologyResponse``),
the input value types (``TopologyTarget``/``TopologyNetwork``/``TopologySource``) and the
pure builders (``build_hosts``/``build_networks``/``build_mermaid``). Everything here is
read-only and side-effect-free: no Docker call, no database access.

The data comes from one :class:`TopologySource`, assembled by
:mod:`app.services.environment.topology_service`:

* the Fixed_Attackers (``FIXED_ATTACKERS``) are always shown;
* the networks are the attacker plane plus the Target_Networks of the latest Run (a
  variable count, labelled with the planner's Network_Key);
* ``source="live"`` means the members were read from a verified live snapshot,
  ``source="planned"`` means they come from the stored ``run_targets`` rows and the
  Network_Leases / Address_Leases (the Docker Engine could not be read, or the Run has
  nothing to read yet).

``isolated`` is never claimed by this module: the service sets it, and only when the
verification is ``verified``.

_Requirements: 12.1, 12.2, 12.3, 12.4, 12.5, 12.6_
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path as FsPath
from typing import Literal

from pydantic import BaseModel, Field

from app.services.environment.lab_topology import AttackerHost

Verification = Literal["verified", "unverifiable", "not_applicable"]
HostSource = Literal["live", "planned"]

#: Display label of the fixed attacker plane (the compose key of the network).
ATTACKER_PLANE_LABEL = "caldera-kali-network"

# ---------------------------------------------------------------------------
# Response models
# ---------------------------------------------------------------------------


class HostView(BaseModel):
    """One lab host: its name, container, role and addresses (one per attachment)."""

    name: str
    container: str
    role: str = Field(description="attacker | target")
    ips: list[str] = Field(default_factory=list)
    role_key: str | None = Field(
        default=None, description="Target_Role of a target; null for an attacker."
    )
    image: str | None = Field(default=None, description="Image the target runs; null if unknown.")
    source: HostSource = Field(
        default="planned",
        description="live: read from the Docker Engine; planned: from the stored plan and leases.",
    )


class NetworkView(BaseModel):
    """One internal-only lab network and the hosts attached to it.

    ``name`` is the planner's Network_Key for a Target_Network and the compose label for the
    attacker plane.
    """

    name: str
    subnet: str
    internal: bool = True
    hosts: list[str] = Field(default_factory=list)


class TopologyResponse(BaseModel):
    """The lab topology of a campaign (latest Run) + a Mermaid diagram of it."""

    campaign_id: str
    name: str
    isolated: bool = Field(
        default=False,
        description=(
            "True only when the verification is 'verified' and the isolation check passed on "
            "a fresh live snapshot. Never true for something that was not verified live."
        ),
    )
    verification: Verification = Field(
        default="not_applicable",
        description=(
            "verified: the Docker Engine was read; unverifiable: it could not be read, so the "
            "planned hosts are shown; not_applicable: the campaign has no Run with targets."
        ),
    )
    hosts: list[HostView]
    networks: list[NetworkView]
    mermaid: str
    compose_file: str | None = None


# ---------------------------------------------------------------------------
# Builder inputs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TopologyTarget:
    """One target to draw: its Target_Role, container and image (if known)."""

    role_key: str
    container: str
    image: str | None = None


@dataclass(frozen=True)
class TopologyNetwork:
    """One network to draw and the addresses of its members.

    ``members`` maps a container name to its address on this network (``None`` when the
    address is unknown). It is the single source of every host address and every edge.
    """

    label: str
    subnet: str
    internal: bool
    members: Mapping[str, str | None] = field(default_factory=dict)


@dataclass(frozen=True)
class TopologySource:
    """Everything the pure builders need, with the provenance of the data."""

    source: HostSource
    verification: Verification
    networks: Sequence[TopologyNetwork] = ()
    targets: Sequence[TopologyTarget] = ()


# ---------------------------------------------------------------------------
# Pure builders
# ---------------------------------------------------------------------------


def _target_host_name(role_key: str, taken: set[str]) -> str:
    """Host name of a target: its role key, prefixed when it would clash with another host."""
    name = role_key
    while name in taken:
        name = f"target_{name}"
    return name


def _member_ips(networks: Sequence[TopologyNetwork]) -> dict[str, list[str]]:
    """Container name -> its addresses, one per attachment, in network order."""
    ips: dict[str, list[str]] = {}
    for net in networks:
        for container, ip in net.members.items():
            if ip:
                ips.setdefault(container, []).append(ip)
    return ips


def build_hosts(
    attackers: Sequence[AttackerHost],
    targets: Sequence[TopologyTarget],
    source: TopologySource,
) -> list[HostView]:
    """Build the hosts: every Fixed_Attacker, then one host per target (pure).

    Each host appears once. Its addresses are the ones of its attachments in
    ``source.networks``. The attackers are always listed, even when no network reports them.
    """
    ips = _member_ips(source.networks)
    hosts: list[HostView] = [
        HostView(
            name=attacker.name,
            container=attacker.container,
            role="attacker",
            ips=ips.get(attacker.container, []),
            source=source.source,
        )
        for attacker in attackers
    ]
    taken = {h.name for h in hosts}
    for target in sorted(targets, key=lambda t: t.role_key):
        name = _target_host_name(target.role_key, taken)
        taken.add(name)
        hosts.append(
            HostView(
                name=name,
                container=target.container,
                role="target",
                ips=ips.get(target.container, []),
                role_key=target.role_key,
                image=target.image,
                source=source.source,
            )
        )
    return hosts


def build_networks(source: TopologySource, hosts: Sequence[HostView]) -> list[NetworkView]:
    """Build one :class:`NetworkView` per network of ``source`` (pure).

    ``NetworkView.hosts`` lists the names of the drawn hosts attached to the network. A
    member that is not a drawn host (for example an unlabeled foreign container) is not
    listed here: the isolation check reports it, and the diagram never invents a host.
    """
    name_by_container = {h.container: h.name for h in hosts}
    views: list[NetworkView] = []
    for net in source.networks:
        views.append(
            NetworkView(
                name=net.label,
                subnet=net.subnet,
                internal=net.internal,
                hosts=[name_by_container[c] for c in net.members if c in name_by_container],
            )
        )
    return views


_UNSAFE_ID = re.compile(r"\W")
_UNSAFE_LABEL = re.compile(r"[\"<>`{}|\[\]]")


def _node_id(prefix: str, name: str) -> str:
    """Mermaid-safe node id. The prefix keeps hosts, networks and style classes apart."""
    return f"{prefix}_{_UNSAFE_ID.sub('_', name)}"


def _label(text: str) -> str:
    return _UNSAFE_LABEL.sub("'", text)


def _ip_on_network(host_ips: Sequence[str], subnet: str) -> str:
    """The address of a host inside ``subnet``, or ``?`` when none is."""
    try:
        network = ipaddress.ip_network(subnet, strict=False)
    except ValueError:
        return "?"
    for ip in host_ips:
        try:
            if ipaddress.ip_address(ip) in network:
                return ip
        except ValueError:
            continue
    return "?"


def build_mermaid(hosts: list[HostView], networks: list[NetworkView]) -> str:
    """Render a Mermaid flowchart of the lab topology.

    Each host is a single node labelled with its role, container and every address. Each
    network is a separate hexagon (name + subnet). One edge per attachment, labelled with the
    host's address on that network, so a host on several networks has one node and several
    edges and the number of edges equals the number of attachments.
    """
    by_name = {h.name: h for h in hosts}
    lines: list[str] = ["flowchart TB"]

    attacker_ids: list[str] = []
    target_ids: list[str] = []
    for h in hosts:
        hid = _node_id("h", h.name)
        role = "\U0001f5e1\ufe0f atacante" if h.role == "attacker" else "\U0001f3af alvo"
        ifaces = " / ".join(h.ips) if h.ips else "?"
        label = f"{_label(h.name)}<br/>{role}<br/>{_label(h.container)}<br/>{_label(ifaces)}"
        lines.append(f'  {hid}["{label}"]')
        (attacker_ids if h.role == "attacker" else target_ids).append(hid)

    net_ids: list[str] = []
    for net in networks:
        nid = _node_id("net", net.name)
        net_ids.append(nid)
        lines.append(f'  {nid}{{{{"\U0001f310 {_label(net.name)}<br/>{_label(net.subnet)}"}}}}')

    for net in networks:
        nid = _node_id("net", net.name)
        for host_name in net.hosts:
            host = by_name.get(host_name)
            if host is None:
                continue
            ip = _ip_on_network(host.ips, net.subnet)
            lines.append(f"  {_node_id('h', host_name)} ---|{_label(ip)}| {nid}")

    lines.append("  classDef attacker fill:#fee2e2,stroke:#dc2626,color:#111;")
    lines.append("  classDef target fill:#dbeafe,stroke:#2563eb,color:#111;")
    lines.append("  classDef network fill:#f3e8ff,stroke:#7c3aed,color:#111;")
    if attacker_ids:
        lines.append(f"  class {','.join(attacker_ids)} attacker;")
    if target_ids:
        lines.append(f"  class {','.join(target_ids)} target;")
    if net_ids:
        lines.append(f"  class {','.join(net_ids)} network;")

    return "\n".join(lines)


def compose_path() -> str | None:
    """Best-effort path to the lab compose file, for display only."""
    # app/services/environment/topology_builder.py -> parents[5] = repo root.
    repo_root = FsPath(__file__).resolve().parents[5]
    candidate = repo_root / "ops" / "docker" / "docker-compose.yml"
    return str(candidate) if candidate.exists() else None


__all__ = [
    "ATTACKER_PLANE_LABEL",
    "HostSource",
    "HostView",
    "NetworkView",
    "TopologyNetwork",
    "TopologyResponse",
    "TopologySource",
    "TopologyTarget",
    "Verification",
    "build_hosts",
    "build_mermaid",
    "build_networks",
    "compose_path",
]
