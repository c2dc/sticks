"""Network plan validator: the gate that approves or rejects a network plan (Decision J).

The agent proposes, this module decides. :class:`NetworkPlanValidator` is **pure** (its
outcome is a function of ``(proposal, inputs, context)`` only: no I/O, no clock, no random
source, no logging), **total** (it never raises, a fault is the rule ``V0``), **independent**
(it does not import the proposer, its schema or its parser, and re-checks the shape itself) and
**all or nothing** (any failed rule rejects the whole proposal).

It is the only module that creates an :class:`ApprovedNetworkPlan`. The constructor of that
class needs a module-private mint token and the content carries a SHA-256 seal that every
consumer verifies with :meth:`ApprovedNetworkPlan.verify_seal` before it acts.

Rules (Requirement 21): V0 validator_fault, V1 proposal_shape, V2 network_key, V3 members_valid,
V4 roles_covered, V5 attacker_reachability, V6 network_count, V7 depth_consistency,
V8 token_spellings, V9 token_compat, V10 text_fields, V11 cidr_form, V12 pool_ceiling,
V13 fixed_ranges, V14 proposal_disjoint, V15 leases_disjoint, V16 live_disjoint,
V17 context_verifiable.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import InitVar, dataclass, replace
from types import MappingProxyType
from typing import Any, Literal, NoReturn, final

from app.services.environment.lab_topology import NETWORK_KEY_RE
from app.services.environment.target_plan import NetworkSpec, TargetSpec

__all__ = [
    "RULE_NAMES",
    "ApprovedNetworkPlan",
    "NetworkPlanValidator",
    "PlanInputs",
    "ReservedContext",
    "RuleFailure",
    "ValidationOutcome",
    "format_failure",
    "proposal_from_networks",
    "role_structure_violations",
    "structure_violations",
]

Origin = Literal["agent", "rules"]

RULE_NAMES: Mapping[str, str] = MappingProxyType(
    {
        "V0": "validator_fault",
        "V1": "proposal_shape",
        "V2": "network_key",
        "V3": "members_valid",
        "V4": "roles_covered",
        "V5": "attacker_reachability",
        "V6": "network_count",
        "V7": "depth_consistency",
        "V8": "token_spellings",
        "V9": "token_compat",
        "V10": "text_fields",
        "V11": "cidr_form",
        "V12": "pool_ceiling",
        "V13": "fixed_ranges",
        "V14": "proposal_disjoint",
        "V15": "leases_disjoint",
        "V16": "live_disjoint",
        "V17": "context_verifiable",
    }
)

_KEY_RE = re.compile(NETWORK_KEY_RE)
_MAX_PROPOSAL_BYTES = 16 * 1024
_MAX_LIST_ENTRIES = 32
_MAX_RATIONALE = 500
_MAX_SUMMARY = 1000
_MAX_CIDR_LENGTH = 18
_REQUIRED_PREFIX = 24
_ENTRY_FIELDS = frozenset(
    {"network_key", "member_roles", "attacker_reachable", "depth", "rationale"}
)
_ENTRY_OPTIONAL = frozenset({"aliases", "cidr"})
_CIDR_CHARS = frozenset("0123456789./")
_CIDR_RE = re.compile(r"^([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})/([0-9]{1,2})$")
_RFC1918 = tuple(
    ipaddress.IPv4Network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)
_MAX_DETAIL = 160
_MAX_V1_FAILURES = 10

# --------------------------------------------------------------------------------------
# Public value types
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ReservedContext:
    """Everything the validator knows about the ranges in use, passed in as plain data."""

    pool: ipaddress.IPv4Network
    attacker_plane: ipaddress.IPv4Network
    caldera_mgmt: ipaddress.IPv4Network
    legacy: tuple[ipaddress.IPv4Network, ...]
    app_network: tuple[ipaddress.IPv4Network, ...]
    leased: tuple[ipaddress.IPv4Network, ...]
    live: frozenset[ipaddress.IPv4Network]
    verifiable: bool


@dataclass(frozen=True)
class PlanInputs:
    role_keys: frozenset[str]
    issued_tokens: Mapping[str, tuple[str, str]]  # token spelling -> (role, baseline network key)
    max_networks: int
    origin: Origin


@dataclass(frozen=True)
class RuleFailure:
    rule: str  # "V12"
    name: str  # "pool_ceiling"
    network_key: str | None
    detail: str  # bounded, no control characters


# The only way to build an ApprovedNetworkPlan: this token never leaves the module.
_MINT_TOKEN = object()


def _canonical_networks(networks: Iterable[NetworkSpec]) -> list[dict[str, Any]]:
    return [n.model_dump(mode="json") for n in networks]


def _digest(payload: object) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _networks_digest(networks: Iterable[NetworkSpec]) -> str:
    return _digest(_canonical_networks(networks))


def _seal_digest(
    networks: Iterable[NetworkSpec],
    hints: Mapping[str, ipaddress.IPv4Network],
    source: str,
) -> str:
    return _digest(
        {
            "networks": _canonical_networks(networks),
            "subnet_hints": {k: str(v) for k, v in sorted(hints.items())},
            "source": source,
        }
    )


@final
@dataclass(frozen=True)
class ApprovedNetworkPlan:
    """The capability: a network plan that passed every rule (Decision J, Type layer).

    Constructible only inside this module (the ``mint`` argument must be the private token).
    Copying returns the same immutable object and pickling is refused. Consumers call
    :meth:`verify_seal` and refuse a plan whose content no longer matches its seal.
    """

    networks: tuple[NetworkSpec, ...]  # canonical: by (depth, key), members and aliases sorted
    subnet_hints: Mapping[str, ipaddress.IPv4Network]  # empty for origin "rules"
    source: Origin
    plan_sha256: str  # over the canonical networks only, never over the hints
    seal: str  # over (networks, subnet_hints, source)
    mint: InitVar[object]

    def __post_init__(self, mint: object) -> None:
        if mint is not _MINT_TOKEN:
            raise TypeError("ApprovedNetworkPlan can only be created by NetworkPlanValidator")

    def verify_seal(self) -> bool:
        """True only when the content still hashes to ``plan_sha256`` and ``seal``."""
        try:
            return self.plan_sha256 == _networks_digest(
                self.networks
            ) and self.seal == _seal_digest(self.networks, self.subnet_hints, self.source)
        except Exception:  # noqa: BLE001 - a broken plan never verifies
            return False

    def __copy__(self) -> ApprovedNetworkPlan:
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> ApprovedNetworkPlan:
        return self

    def __reduce__(self) -> NoReturn:
        raise TypeError("ApprovedNetworkPlan cannot be pickled or rebuilt")


@dataclass(frozen=True)
class ValidationOutcome:
    plan: ApprovedNetworkPlan | None  # not None if and only if failures is empty
    failures: tuple[RuleFailure, ...]
    evaluated: tuple[str, ...]


def format_failure(failure: RuleFailure) -> str:
    """``"V6 network_count: detail"``, with the network key when the rule is per network."""
    where = f" [{failure.network_key}]" if failure.network_key else ""
    return f"{failure.rule} {failure.name}{where}: {failure.detail}"


# --------------------------------------------------------------------------------------
# Internal canonical network (what every rule reads)
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Net:
    key: str
    members: tuple[str, ...]
    reachable: bool
    depth: int
    cidr: str | None
    rationale: str
    aliases: tuple[str, ...]


def _sort_key(net: _Net) -> tuple[Any, ...]:
    return (net.depth, net.key, net.members, net.cidr or "", net.rationale, net.aliases)


def _from_specs(networks: Iterable[NetworkSpec]) -> list[_Net]:
    nets = [
        _Net(
            key=n.network_key,
            members=tuple(sorted(n.member_roles)),
            reachable=n.attacker_reachable,
            depth=n.depth,
            cidr=None,
            rationale=n.rationale,
            aliases=tuple(sorted(n.aliases)),
        )
        for n in networks
    ]
    return sorted(nets, key=_sort_key)


def _safe(text: object, limit: int = _MAX_DETAIL) -> str:
    """Bounded text without control characters, safe to log and to echo to the agent."""
    raw = text if isinstance(text, str) else repr(text)
    cleaned = "".join(ch if ch.isprintable() else "?" for ch in raw)
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 3] + "..."


def _fail(rule: str, key: str | None, detail: str) -> RuleFailure:
    safe_key = key if key is not None and _KEY_RE.match(key) else None
    return RuleFailure(rule, RULE_NAMES[rule], safe_key, _safe(detail))


def _failure_order(failure: RuleFailure) -> tuple[str, str, str]:
    return (
        f"{int(failure.rule[1:]):02d}",
        failure.network_key or "",
        failure.detail,
    )


# --------------------------------------------------------------------------------------
# V1: shape
# --------------------------------------------------------------------------------------


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _string_list(value: object) -> bool:
    return (
        isinstance(value, list)
        and len(value) <= _MAX_LIST_ENTRIES
        and all(isinstance(v, str) for v in value)
    )


def _entry_problems(
    entry: object, origin: Origin
) -> tuple[_Net | None, list[tuple[str | None, str]]]:
    if not isinstance(entry, Mapping):
        return None, [(None, "a network entry is not a mapping")]
    keys = list(entry.keys())
    label = entry.get("network_key") if isinstance(entry.get("network_key"), str) else None
    problems: list[tuple[str | None, str]] = []
    if any(not isinstance(k, str) for k in keys):
        problems.append((label, "an entry has a non-string key"))
    names = {k for k in keys if isinstance(k, str)}
    required = _ENTRY_FIELDS | ({"cidr"} if origin == "agent" else set())
    missing = sorted(required - names)
    unknown = sorted(names - _ENTRY_FIELDS - _ENTRY_OPTIONAL)
    if missing:
        problems.append((label, f"missing keys {missing}"))
    if unknown:
        problems.append((label, f"unknown keys {unknown}"))
    if problems:
        return None, problems

    if not isinstance(entry["network_key"], str):
        problems.append((None, "network_key must be a string"))
    if not _string_list(entry["member_roles"]):
        problems.append((label, "member_roles must be a list of at most 32 strings"))
    if not isinstance(entry["attacker_reachable"], bool):
        problems.append((label, "attacker_reachable must be a boolean"))
    if not _is_int(entry["depth"]):
        problems.append((label, "depth must be an integer"))
    if not isinstance(entry["rationale"], str):
        problems.append((label, "rationale must be a string"))
    aliases = entry.get("aliases", [])
    if not _string_list(aliases):
        problems.append((label, "aliases must be a list of at most 32 strings"))
    cidr = entry.get("cidr")
    if cidr is not None and not isinstance(cidr, str):
        problems.append((label, "cidr must be a string or null"))
    if problems:
        return None, problems
    return (
        _Net(
            key=entry["network_key"],
            members=tuple(sorted(entry["member_roles"])),
            reachable=entry["attacker_reachable"],
            depth=entry["depth"],
            cidr=cidr,
            rationale=entry["rationale"],
            aliases=tuple(sorted(aliases)),
        ),
        [],
    )


def _check_shape(
    proposal: object, inputs: PlanInputs
) -> tuple[list[_Net], str | None, list[RuleFailure]]:
    def reject(problems: Iterable[tuple[str | None, str]]) -> list[RuleFailure]:
        unique = sorted(set(problems), key=lambda p: (p[0] or "", p[1]))
        return [_fail("V1", key, detail) for key, detail in unique[:_MAX_V1_FAILURES]]

    if not isinstance(proposal, Mapping):
        return [], None, reject([(None, f"proposal is not a mapping ({type(proposal).__name__})")])
    top = list(proposal.keys())
    top_problems: list[tuple[str | None, str]] = []
    if any(not isinstance(k, str) for k in top):
        top_problems.append((None, "the proposal has a non-string key"))
    names = {k for k in top if isinstance(k, str)}
    if "networks" not in names:
        top_problems.append((None, "missing key networks"))
    unknown = sorted(names - {"networks", "summary"})
    if unknown:
        top_problems.append((None, f"unknown top-level keys {unknown}"))
    summary = proposal.get("summary")
    if "summary" in names and not isinstance(summary, str):
        top_problems.append((None, "summary must be a string"))
    entries = proposal.get("networks")
    limit = 4 * inputs.max_networks
    if "networks" in names and not isinstance(entries, list):
        top_problems.append((None, "networks must be a list"))
    elif isinstance(entries, list) and not 1 <= len(entries) <= limit:
        top_problems.append((None, f"networks has {len(entries)} entries, allowed 1..{limit}"))
    if top_problems or not isinstance(entries, list):
        return [], None, reject(top_problems)

    nets: list[_Net] = []
    problems: list[tuple[str | None, str]] = []
    for entry in entries:
        net, entry_problems = _entry_problems(entry, inputs.origin)
        problems.extend(entry_problems)
        if net is not None:
            nets.append(net)
    if problems:
        return [], None, reject(problems)

    nets.sort(key=_sort_key)
    try:
        size = len(
            json.dumps(
                {
                    "networks": [
                        [
                            n.key,
                            list(n.members),
                            n.reachable,
                            n.depth,
                            n.cidr,
                            n.rationale,
                            list(n.aliases),
                        ]
                        for n in nets
                    ],
                    "summary": summary,
                },
                ensure_ascii=False,
            ).encode("utf-8")
        )
    except (TypeError, ValueError):
        return [], None, reject([(None, "the proposal cannot be serialized")])
    if size > _MAX_PROPOSAL_BYTES:
        return [], None, reject([(None, f"serialized proposal has {size} bytes, allowed 16384")])
    return nets, summary if isinstance(summary, str) else None, []


# --------------------------------------------------------------------------------------
# V2 .. V10: structure rules (shared with the RuleNetworkPlanner self-check)
# --------------------------------------------------------------------------------------


def _v2_network_key(nets: Sequence[_Net], inputs: PlanInputs) -> list[RuleFailure]:
    out = [
        _fail("V2", None, f"invalid network_key {_safe(n.key, 40)}")
        for n in nets
        if not _KEY_RE.match(n.key)
    ]
    counts = Counter(n.key for n in nets)
    out.extend(
        _fail("V2", key, "duplicate network_key") for key, c in sorted(counts.items()) if c > 1
    )
    return out


def _v3_members(nets: Sequence[_Net], inputs: PlanInputs) -> list[RuleFailure]:
    out: list[RuleFailure] = []
    for n in nets:
        if not n.members:
            out.append(_fail("V3", n.key, "network has no member"))
        if len(set(n.members)) != len(n.members):
            out.append(_fail("V3", n.key, "network repeats a member"))
        unknown = sorted(set(n.members) - inputs.role_keys)
        if unknown:
            out.append(_fail("V3", n.key, f"unknown roles {unknown}"))
    return out


def _v4_coverage(nets: Sequence[_Net], inputs: PlanInputs) -> list[RuleFailure]:
    covered = {r for n in nets for r in n.members}
    orphans = sorted(inputs.role_keys - covered)
    return [_fail("V4", None, f"roles in no network {orphans}")] if orphans else []


def _reachable_roles(nets: Sequence[_Net]) -> set[str]:
    reached = [n for n in nets if n.reachable]
    roles: set[str] = {r for n in reached for r in n.members}
    seen = {id(n) for n in reached}
    changed = True
    while changed:
        changed = False
        for n in nets:
            if id(n) not in seen and roles.intersection(n.members):
                seen.add(id(n))
                roles.update(n.members)
                changed = True
    return roles


def _v5_reachability(nets: Sequence[_Net], inputs: PlanInputs) -> list[RuleFailure]:
    if not any(n.reachable for n in nets):
        return [_fail("V5", None, "no network is attacker-reachable")]
    unreachable = sorted(inputs.role_keys - _reachable_roles(nets))
    if unreachable:
        return [_fail("V5", None, f"roles not reachable from an attacker network {unreachable}")]
    return []


def _v6_count(nets: Sequence[_Net], inputs: PlanInputs) -> list[RuleFailure]:
    if len(nets) < 1 or len(nets) > inputs.max_networks:
        return [_fail("V6", None, f"{len(nets)} networks, allowed 1..{inputs.max_networks}")]
    return []


def _v7_depth(nets: Sequence[_Net], inputs: PlanInputs) -> list[RuleFailure]:
    out: list[RuleFailure] = []
    for n in nets:
        if not 0 <= n.depth <= inputs.max_networks - 1:
            out.append(_fail("V7", n.key, f"depth {n.depth} outside 0..{inputs.max_networks - 1}"))
        if n.reachable != (n.depth == 0):
            out.append(_fail("V7", n.key, "attacker_reachable and depth 0 must agree"))
    return out


def _spelling(role: str, key: str | None = None) -> str:
    middle = "" if key is None else "_" + key.upper()
    return "{{TARGET_" + role.upper() + middle + "_IP}}"


def _v8_spellings(nets: Sequence[_Net], inputs: PlanInputs) -> list[RuleFailure]:
    table: dict[str, tuple[str, str]] = {}
    clashes: set[str] = set()

    def add(token: str, target: tuple[str, str]) -> None:
        previous = table.setdefault(token, target)
        if previous != target:
            clashes.add(token)

    for role in sorted(inputs.role_keys):
        own = sorted((n for n in nets if role in n.members), key=lambda n: (n.depth, n.key))
        if not own:
            continue
        add(_spelling(role), (role, own[0].key))
        for n in own:
            add(_spelling(role, n.key), (role, n.key))
            for alias in n.aliases:
                add(_spelling(role, alias), (role, n.key))
    return [_fail("V8", None, f"ambiguous spelling {_safe(t, 80)}") for t in sorted(clashes)]


def _v9_token_compat(nets: Sequence[_Net], inputs: PlanInputs) -> list[RuleFailure]:
    out: list[RuleFailure] = []
    for token, (role, key) in sorted(inputs.issued_tokens.items()):
        owners = [n for n in nets if n.key == key or key in n.aliases]
        if len(owners) != 1:
            out.append(
                _fail("V9", None, f"token {_safe(token, 80)} resolves to {len(owners)} networks")
            )
        elif role not in owners[0].members:
            out.append(
                _fail("V9", owners[0].key, f"token {_safe(token, 80)}: role is not a member")
            )
    issued_keys = {key for _, key in inputs.issued_tokens.values()}
    for n in nets:
        for alias in n.aliases:
            # A rules plan (trusted code) may keep aliases of baseline keys that no token used.
            if inputs.origin == "agent" and alias not in issued_keys:
                out.append(
                    _fail("V9", n.key, f"alias {_safe(alias, 20)} is not an issued baseline key")
                )
            if alias == n.key:
                out.append(_fail("V9", n.key, f"alias {_safe(alias, 20)} equals its own key"))
            if any(o is not n and o.key == alias for o in nets):
                out.append(
                    _fail("V9", n.key, f"alias {_safe(alias, 20)} is the key of another network")
                )
            if sum(1 for o in nets if alias in o.aliases) > 1:
                out.append(_fail("V9", n.key, f"alias {_safe(alias, 20)} is claimed twice"))
    return out


def _v10_text(
    nets: Sequence[_Net], inputs: PlanInputs, summary: str | None = None
) -> list[RuleFailure]:
    out: list[RuleFailure] = []
    for n in nets:
        text = n.rationale
        if not text.strip():
            out.append(_fail("V10", n.key, "rationale is empty"))
        elif len(text) > _MAX_RATIONALE:
            out.append(_fail("V10", n.key, f"rationale has {len(text)} characters, allowed 500"))
        elif any(not ch.isprintable() for ch in text):
            out.append(_fail("V10", n.key, "rationale has a control character or a line break"))
        if any(not _KEY_RE.match(a) for a in n.aliases):
            out.append(_fail("V10", n.key, "an alias does not match the key pattern"))
    if summary is not None and len(summary) > _MAX_SUMMARY:
        out.append(_fail("V10", None, f"summary has {len(summary)} characters, allowed 1000"))
    return out


# --------------------------------------------------------------------------------------
# V11 .. V17: CIDR rules
# --------------------------------------------------------------------------------------


def _parse_cidr(text: str) -> tuple[ipaddress.IPv4Network | None, str]:
    if len(text) > _MAX_CIDR_LENGTH:
        return None, "longer than 18 characters"
    if any(ch not in _CIDR_CHARS for ch in text):
        return None, "contains a character other than a digit, '.' or '/'"
    match = _CIDR_RE.match(text)
    if match is None:
        return None, "not in the form a.b.c.d/n"
    parts = match.groups()
    if any(len(p) > 1 and p.startswith("0") for p in parts) or any(int(p) > 255 for p in parts[:4]):
        return None, "leading zero or octet above 255"
    try:
        network = ipaddress.IPv4Network(text, strict=True)
    except ValueError:
        return None, "not a strict IPv4 network (host bits set)"
    if network.prefixlen != _REQUIRED_PREFIX:
        return None, f"prefix length /{network.prefixlen}, only /24 is allowed"
    if not any(network.subnet_of(r) for r in _RFC1918):
        return None, "not a private RFC 1918 network"
    if (
        network.is_loopback
        or network.is_link_local
        or network.is_multicast
        or network.is_unspecified
    ):
        return None, "loopback, link-local, multicast or unspecified"
    return network, ""


def _parsed_cidrs(nets: Sequence[_Net]) -> dict[int, ipaddress.IPv4Network]:
    """Index in ``nets`` -> parsed CIDR, for the entries whose CIDR is well formed."""
    parsed: dict[int, ipaddress.IPv4Network] = {}
    for i, n in enumerate(nets):
        if n.cidr is not None:
            network, _ = _parse_cidr(n.cidr)
            if network is not None:
                parsed[i] = network
    return parsed


def _v11_cidr_form(nets: Sequence[_Net], inputs: PlanInputs) -> list[RuleFailure]:
    out: list[RuleFailure] = []
    for n in nets:
        if n.cidr is None:
            if inputs.origin == "agent":
                out.append(_fail("V11", n.key, "network has no cidr"))
            continue
        network, reason = _parse_cidr(n.cidr)
        if network is None:
            out.append(_fail("V11", n.key, f"cidr {_safe(n.cidr, 24)}: {reason}"))
    return out


def _v12_pool(nets: Sequence[_Net], ctx: ReservedContext) -> list[RuleFailure]:
    return [
        _fail("V12", nets[i].key, f"{c} is not inside the pool {ctx.pool}")
        for i, c in _parsed_cidrs(nets).items()
        if not c.subnet_of(ctx.pool)
    ]


def _v13_fixed(nets: Sequence[_Net], ctx: ReservedContext) -> list[RuleFailure]:
    ranges: list[tuple[str, ipaddress.IPv4Network]] = [
        ("the attacker plane", ctx.attacker_plane),
        ("caldera-mgmt-network", ctx.caldera_mgmt),
        *(("a legacy subnet", r) for r in ctx.legacy),
        *(("sticks-app-network", r) for r in ctx.app_network),
    ]
    out: list[RuleFailure] = []
    for i, c in _parsed_cidrs(nets).items():
        for label, other in ranges:
            if c.overlaps(other):
                out.append(_fail("V13", nets[i].key, f"{c} overlaps {label} {other}"))
    return out


def _v14_proposal_disjoint(nets: Sequence[_Net]) -> list[RuleFailure]:
    parsed = _parsed_cidrs(nets)
    out: list[RuleFailure] = []
    for i, c in parsed.items():
        others = sorted({nets[j].key for j, d in parsed.items() if j != i and c.overlaps(d)})
        if others:
            out.append(_fail("V14", nets[i].key, f"{c} overlaps the cidr of {others}"))
    return out


def _overlap_with(
    nets: Sequence[_Net], rule: str, label: str, ranges: Collection[ipaddress.IPv4Network]
) -> list[RuleFailure]:
    ordered = sorted(ranges, key=lambda r: (int(r.network_address), r.prefixlen))
    out: list[RuleFailure] = []
    for i, c in _parsed_cidrs(nets).items():
        hit = next((r for r in ordered if c.overlaps(r)), None)
        if hit is not None:
            out.append(_fail(rule, nets[i].key, f"{c} overlaps {label} {hit}"))
    return out


def _v17_verifiable(nets: Sequence[_Net], ctx: ReservedContext) -> list[RuleFailure]:
    if not ctx.verifiable and any(n.cidr is not None for n in nets):
        return [_fail("V17", None, "leases or Docker networks could not be read completely")]
    return []


# --------------------------------------------------------------------------------------
# Rule tables
# --------------------------------------------------------------------------------------

_StructureRule = Callable[[Sequence[_Net], PlanInputs], list[RuleFailure]]

_STRUCTURE_RULES: tuple[tuple[str, _StructureRule], ...] = (
    ("V2", _v2_network_key),
    ("V3", _v3_members),
    ("V4", _v4_coverage),
    ("V5", _v5_reachability),
    ("V6", _v6_count),
    ("V7", _v7_depth),
    ("V8", _v8_spellings),
)


def role_structure_violations(
    role_keys: Collection[str], networks: Sequence[NetworkSpec], max_networks: int
) -> list[RuleFailure]:
    """Rules V2 to V8 and V10 for a list of networks (the RuleNetworkPlanner self-check)."""
    inputs = PlanInputs(
        role_keys=frozenset(role_keys),
        issued_tokens=MappingProxyType({}),
        max_networks=max_networks,
        origin="rules",
    )
    nets = _from_specs(networks)
    failures: list[RuleFailure] = []
    for _, rule in _STRUCTURE_RULES:
        failures.extend(rule(nets, inputs))
    failures.extend(_v10_text(nets, inputs))
    return sorted(failures, key=_failure_order)


def structure_violations(
    specs: Sequence[TargetSpec], networks: Sequence[NetworkSpec], *, max_networks: int
) -> list[RuleFailure]:
    """Rules V2 to V8 and V10, pure. Same code as the validator uses."""
    return role_structure_violations({s.role_key for s in specs}, networks, max_networks)


def proposal_from_networks(networks: Iterable[NetworkSpec]) -> dict[str, Any]:
    """A plain mapping of a deterministic plan (no ``cidr``), the input for ``origin="rules"``."""
    return {
        "networks": [
            {
                "network_key": n.network_key,
                "member_roles": list(n.member_roles),
                "attacker_reachable": n.attacker_reachable,
                "depth": n.depth,
                "rationale": n.rationale,
                "aliases": list(n.aliases),
            }
            for n in networks
        ]
    }


# --------------------------------------------------------------------------------------
# The validator
# --------------------------------------------------------------------------------------


class NetworkPlanValidator:
    """The gate. Stateless: every call is a pure function of its arguments."""

    def approve(
        self, proposal: object, inputs: PlanInputs, context: ReservedContext
    ) -> ValidationOutcome:
        """Approve or reject the whole proposal. Total: never raises (a fault is V0)."""
        try:
            return self._approve(proposal, inputs, context)
        except Exception as exc:  # noqa: BLE001 - fail closed (V0)
            return ValidationOutcome(
                plan=None,
                failures=(
                    RuleFailure("V0", RULE_NAMES["V0"], None, _safe(type(exc).__name__, 80)),
                ),
                evaluated=("V0",),
            )

    def approve_rule_plan(
        self, networks: Sequence[NetworkSpec], inputs: PlanInputs, context: ReservedContext
    ) -> ValidationOutcome:
        """Validate the RuleNetworkPlanner's own plan (origin ``rules``, no CIDR)."""
        try:
            rules_inputs = replace(inputs, origin="rules")
            return self.approve(proposal_from_networks(networks), rules_inputs, context)
        except Exception as exc:  # noqa: BLE001 - fail closed (V0)
            return ValidationOutcome(
                None,
                (RuleFailure("V0", RULE_NAMES["V0"], None, _safe(type(exc).__name__, 80)),),
                ("V0",),
            )

    def _approve(
        self, proposal: object, inputs: PlanInputs, ctx: ReservedContext
    ) -> ValidationOutcome:
        if inputs.origin not in ("agent", "rules"):
            raise ValueError("unknown origin")
        nets, summary, shape_failures = _check_shape(proposal, inputs)
        if shape_failures:
            return ValidationOutcome(
                None, tuple(sorted(shape_failures, key=_failure_order)), ("V1",)
            )

        evaluated = ["V1"]
        failures: list[RuleFailure] = []
        for code, rule in _STRUCTURE_RULES:
            evaluated.append(code)
            failures.extend(rule(nets, inputs))
        evaluated.append("V9")
        failures.extend(_v9_token_compat(nets, inputs))
        evaluated.append("V10")
        failures.extend(_v10_text(nets, inputs, summary))

        if inputs.origin == "agent" or any(n.cidr is not None for n in nets):
            evaluated.append("V11")
            failures.extend(_v11_cidr_form(nets, inputs))
            evaluated.append("V17")
            failures.extend(_v17_verifiable(nets, ctx))
            evaluated.append("V12")
            failures.extend(_v12_pool(nets, ctx))
            evaluated.append("V13")
            failures.extend(_v13_fixed(nets, ctx))
            evaluated.append("V14")
            failures.extend(_v14_proposal_disjoint(nets))
            evaluated.append("V15")
            failures.extend(_overlap_with(nets, "V15", "a leased subnet", ctx.leased))
            evaluated.append("V16")
            failures.extend(_overlap_with(nets, "V16", "a live Docker subnet", ctx.live))

        order = tuple(sorted(evaluated, key=lambda c: int(c[1:])))
        if failures:
            return ValidationOutcome(None, tuple(sorted(failures, key=_failure_order)), order)
        return ValidationOutcome(_mint(nets, inputs.origin), (), order)


def _mint(nets: Sequence[_Net], origin: Origin) -> ApprovedNetworkPlan:
    """The only place an ApprovedNetworkPlan is created."""
    parsed = _parsed_cidrs(nets)
    specs = tuple(
        NetworkSpec(
            network_key=n.key,
            member_roles=sorted(n.members),
            attacker_reachable=n.reachable,
            depth=n.depth,
            rationale=n.rationale,
            signals=[],
            aliases=sorted(n.aliases),
        )
        for n in sorted(nets, key=_sort_key)
    )
    hints = MappingProxyType({nets[i].key: c for i, c in sorted(parsed.items())})
    return ApprovedNetworkPlan(
        networks=specs,
        subnet_hints=hints,
        source=origin,
        plan_sha256=_networks_digest(specs),
        seal=_seal_digest(specs, hints, origin),
        mint=_MINT_TOKEN,
    )
