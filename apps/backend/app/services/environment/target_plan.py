"""Target plan: roles, baseline network plan and step to role mapping (Decisions A, B, H, I).

This module holds the shared models of the dynamic target provisioning (``TargetSpec``,
``NetworkSpec``, ``StepTarget``, ``TargetPlan``), the seed and refinement of the plan
(:class:`RuleTargetPlanner`) and the deterministic :class:`RuleNetworkPlanner`.

The network list produced here is only the **baseline and fallback**. After the seed, the
networks of a plan change only through :meth:`TargetPlan.with_approved_networks`, which
takes an ``ApprovedNetworkPlan`` minted by the network plan validator (Decision J). The
planner in this module never reads agent output, performs no I/O besides the database reads
of :meth:`RuleTargetPlanner.seed`, and has no clock or random source.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models.domain import (
    AgentRun,
    StixCampaign,
    StixCampaignTechnique,
    StixPackage,
    StixTechnique,
    TechniqueEmulability,
)
from app.services.environment.lab_topology import NETWORK_KEY_RE
from app.services.environment.operationalization import EnvironmentParameters
from app.services.environment.port_extractor import extract_ports

if TYPE_CHECKING:  # the validator module never imports this one back at runtime
    from app.services.environment.network_plan_validator import ApprovedNetworkPlan

__all__ = [
    "BASELINE_NETWORK_KEY",
    "ROLE_KEY_PATTERN",
    "TARGET_TOKEN_RE",
    "NetworkHints",
    "NetworkSpec",
    "Requirement",
    "RuleNetworkPlanner",
    "RuleTargetPlanner",
    "SignalSource",
    "StepArgumentView",
    "StepDiscard",
    "StepTarget",
    "TargetHints",
    "TargetKind",
    "TargetPlan",
    "TargetPlanner",
    "TargetSignal",
    "TargetSpec",
    "TokenSpellingError",
    "UnresolvedTokenError",
    "baseline_structure_violations",
    "build_token_table",
    "compute_plan_hash",
    "load_network_hints",
    "load_target_hints",
    "map_steps",
    "token_spelling",
]

ROLE_KEY_PATTERN = r"^[a-z][a-z0-9_]{0,23}$"
BASELINE_NETWORK_KEY = "main"
# Every "{{TARGET_..._IP}}" string. Both keys may contain "_", so the role is never parsed out
# of a token: the token table is an exact lookup (rule V8).
TARGET_TOKEN_RE = re.compile(r"\{\{TARGET_[A-Z0-9_]+_IP\}\}")

_DATA_DIR = Path(__file__).resolve().parent / "data"
_ROLE_KEY_RE = re.compile(ROLE_KEY_PATTERN)
_MAX_TEXT = 500
_TIER_KEY_ROLE_CHARS = 11
_MAX_TRIGGER_SIGNALS = 20
_HOST_ROLE = "host"


# --------------------------------------------------------------------------------------
# Models
# --------------------------------------------------------------------------------------


class TargetKind(StrEnum):
    LINUX_HOST = "linux_host"
    CONTAINER_RUNTIME_HOST = "container_runtime_host"
    NETWORK_DEVICE = "network_device"
    CLOUD_SERVICE = "cloud_service"


class SignalSource(StrEnum):
    STIX_PLATFORM = "stix_platform"
    EMULABILITY_REASON = "emulability_reason"
    TECHNIQUE_HINT = "technique_hint"
    ENVIRONMENT_PARAMETERS = "environment_parameters"
    STEP_ARGUMENTS = "step_arguments"


class TargetSignal(BaseModel):
    source: SignalSource
    technique_id: str | None = None
    value: str  # platform, reason code, service name, token, ...
    served: bool  # False: no Docker Linux container can satisfy it


class Requirement(BaseModel):
    kind: Literal["package", "binary", "service", "port", "file"]
    name: str  # "nginx", "mysqld", "http", "3306/tcp", "/var/www/html/index.php"
    detail: str | None = None  # version constraint or file purpose


class TargetSpec(BaseModel):
    role_key: str = Field(pattern=ROLE_KEY_PATTERN)
    kind: TargetKind
    target_os: Literal["linux"] = "linux"
    requirements: list[Requirement] = Field(default_factory=list)
    services: list[str] = Field(default_factory=list)
    ports: list[int] = Field(default_factory=list)
    technique_ids: list[str] = Field(default_factory=list)
    step_ids: list[str] = Field(default_factory=list)  # filled by refinement
    signals: list[TargetSignal] = Field(default_factory=list)  # provenance: why this spec exists
    confidence: Literal["high", "low"] = "high"
    # Intel-populated software identity (from RequiredService); empty when unknown.
    software_identity: list[str] = Field(default_factory=list)
    software_version: str | None = None


class NetworkSpec(BaseModel):
    """One target-side network of a Run (from an ApprovedNetworkPlan or the baseline rules)."""

    network_key: str = Field(pattern=NETWORK_KEY_RE)
    member_roles: list[str]  # role keys, sorted, non-empty
    attacker_reachable: bool  # True: Kali is attached to this network
    depth: int  # 0 = attacker-facing tier; d = reached through tier d-1 targets
    rationale: str
    signals: list[TargetSignal] = Field(default_factory=list)
    aliases: list[str] = Field(default_factory=list)  # earlier keys whose tokens resolve here


class StepTarget(BaseModel):
    step_id: str
    primary_role: str | None = None  # None: attacker-local step (no target destination)
    secondary_roles: list[str] = Field(default_factory=list)
    tokens: list[str] = Field(default_factory=list)  # role tokens in order of appearance


@dataclass(frozen=True)
class StepDiscard:
    """A step whose command names a token that is not in the plan (code ``unknown_target_role``)."""

    step_id: str
    code: str
    tokens: tuple[str, ...]


class StepArgumentView(Protocol):
    """The two fields of a Step_Argument that the planner reads."""

    @property
    def id(self) -> str | int: ...

    @property
    def command(self) -> str: ...


class TokenSpellingError(ValueError):
    """Two different (role, network) pairs share one Role_Token spelling (rule V8)."""


class UnresolvedTokenError(ValueError):
    """A Role_Token of a step does not resolve in the plan (rule V9 should prevent this)."""


class TargetPlan(BaseModel):
    run_id: int
    stage: Literal["seed", "final"]
    specs: list[TargetSpec]  # ordered by role_key
    networks: list[NetworkSpec]  # ordered by (depth, network_key)
    # Who produced ``networks``. Not part of the plan hash.
    network_source: Literal["rules_baseline", "agent", "rules"] = "rules_baseline"
    unserved_signals: list[TargetSignal] = Field(default_factory=list)
    step_targets: list[StepTarget] = Field(default_factory=list)  # empty in the seed
    dropped_roles: list[str] = Field(default_factory=list)
    # Rule violations recorded when the baseline planner fell back to ``main`` (Req. 20.17).
    network_notes: list[str] = Field(default_factory=list)
    plan_hash: str = ""

    def networks_of(self, role_key: str) -> list[NetworkSpec]:
        """Networks the role is a member of, ordered by (depth, key). The first is the primary."""
        return _networks_of(self.networks, role_key)

    def primary_network(self, role_key: str) -> NetworkSpec:
        nets = self.networks_of(role_key)
        if not nets:
            raise KeyError(f"role {role_key!r} is a member of no network")
        return nets[0]

    def with_hash(self) -> TargetPlan:
        return self.model_copy(update={"plan_hash": compute_plan_hash(self)})

    def with_approved_networks(self, approved: ApprovedNetworkPlan) -> TargetPlan:
        """The only way the networks of a plan change after the seed (Decision J, Type layer).

        Verifies the seal, copies the networks, sets ``network_source``, recomputes the hash and
        rebuilds ``step_targets`` from the token table.
        """
        from app.services.environment.network_plan_validator import ApprovedNetworkPlan as _Approved

        if not isinstance(approved, _Approved):
            raise TypeError("only an ApprovedNetworkPlan can change the networks of a plan")
        if approved.verify_seal() is False:
            raise ValueError("approved network plan seal does not verify")
        networks = _sorted_networks([n.model_copy(deep=True) for n in approved.networks])
        updated = self.model_copy(
            update={"networks": networks, "network_source": approved.source, "network_notes": []}
        )
        table = build_token_table(updated)
        rebuilt: list[StepTarget] = []
        for step in updated.step_targets:
            unknown = [t for t in step.tokens if t not in table]
            if unknown:
                raise UnresolvedTokenError(f"step {step.step_id}: unresolved tokens {unknown}")
            roles = _dedupe(table[t][0] for t in step.tokens)
            rebuilt.append(
                step.model_copy(
                    update={
                        "primary_role": roles[0] if roles else None,
                        "secondary_roles": roles[1:],
                    }
                )
            )
        return updated.model_copy(update={"step_targets": rebuilt}).with_hash()


class TargetPlanner(Protocol):
    def seed(self, session: Session, run_id: int, technique_set: list[str]) -> TargetPlan: ...

    def refine(
        self,
        seed: TargetPlan,
        params: EnvironmentParameters,
        step_arguments: Sequence[StepArgumentView],
    ) -> TargetPlan: ...


# --------------------------------------------------------------------------------------
# Hints data files
# --------------------------------------------------------------------------------------


class TargetHints(BaseModel):
    """``target_hints.json``: technique id (or parent id) to service groups (= role keys)."""

    groups_by_technique: dict[str, list[str]] = Field(default_factory=dict)

    def groups_for(self, technique_id: str) -> list[str]:
        """Exact id first, then the parent technique of a sub-technique."""
        for key in (technique_id, technique_id.split(".", 1)[0]):
            groups = self.groups_by_technique.get(key)
            if groups:
                return sorted(set(groups))
        return []


class NetworkHints(BaseModel):
    """``network_hints.json``: role key to depth, and the tactics that imply a hop."""

    depth: dict[str, int] = Field(default_factory=dict)
    segmentation_tactics: list[str] = Field(default_factory=list)

    def depth_of(self, role_key: str) -> int:
        return self.depth.get(role_key, 0)


@lru_cache(maxsize=1)
def load_target_hints() -> TargetHints:
    raw = json.loads((_DATA_DIR / "target_hints.json").read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("target_hints.json must be a JSON object")
    groups: dict[str, list[str]] = {}
    for technique_id, value in raw.items():
        if not isinstance(value, list) or not all(
            isinstance(g, str) and _ROLE_KEY_RE.match(g) for g in value
        ):
            raise ValueError(f"target_hints.json: invalid groups for {technique_id!r}")
        groups[str(technique_id)] = list(value)
    return TargetHints(groups_by_technique=groups)


@lru_cache(maxsize=1)
def load_network_hints() -> NetworkHints:
    raw = json.loads((_DATA_DIR / "network_hints.json").read_text(encoding="utf-8"))
    hints = NetworkHints.model_validate(raw)
    if any(d < 0 for d in hints.depth.values()):
        raise ValueError("network_hints.json: depth must be non-negative")
    return hints


# --------------------------------------------------------------------------------------
# Small pure helpers
# --------------------------------------------------------------------------------------


def _dedupe(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _networks_of(networks: Iterable[NetworkSpec], role_key: str) -> list[NetworkSpec]:
    return sorted(
        (n for n in networks if role_key in n.member_roles),
        key=lambda n: (n.depth, n.network_key),
    )


def _sorted_networks(networks: Iterable[NetworkSpec]) -> list[NetworkSpec]:
    return sorted(networks, key=lambda n: (n.depth, n.network_key))


def _signal_sort_key(signal: TargetSignal) -> tuple[str, str, str, bool]:
    return (signal.source.value, signal.technique_id or "", signal.value, signal.served)


def _unique_signals(signals: Iterable[TargetSignal]) -> list[TargetSignal]:
    unique = {_signal_sort_key(s): s for s in signals}
    return [unique[k] for k in sorted(unique)]


def _clean_text(text: str) -> str:
    """One line, no control characters, at most 500 characters (rule V10 shape)."""
    cleaned = "".join(ch if ch.isprintable() else " " for ch in text)
    return " ".join(cleaned.split())[:_MAX_TEXT]


def token_spelling(role_key: str, network_key: str | None = None) -> str:
    """``{{TARGET_<ROLE>_IP}}`` or ``{{TARGET_<ROLE>_<NETWORK_KEY>_IP}}``."""
    if network_key is None:
        return "{{TARGET_" + role_key.upper() + "_IP}}"
    return "{{TARGET_" + role_key.upper() + "_" + network_key.upper() + "_IP}}"


def _token_entries(
    role_keys: Iterable[str], networks: Sequence[NetworkSpec]
) -> list[tuple[str, tuple[str, str]]]:
    """Every (token, (role, network key)) of the plan: short, long and alias spellings."""
    entries: list[tuple[str, tuple[str, str]]] = []
    for role in sorted(role_keys):
        nets = _networks_of(networks, role)
        if not nets:
            continue
        entries.append((token_spelling(role), (role, nets[0].network_key)))
        for net in nets:
            entries.append((token_spelling(role, net.network_key), (role, net.network_key)))
            entries.extend(
                (token_spelling(role, alias), (role, net.network_key)) for alias in net.aliases
            )
    return entries


def _table_from_entries(
    entries: Iterable[tuple[str, tuple[str, str]]],
) -> dict[str, tuple[str, str]]:
    table: dict[str, tuple[str, str]] = {}
    for token, target in entries:
        previous = table.get(token)
        if previous is not None and previous != target:
            raise TokenSpellingError(f"token spelling {token} is ambiguous")
        table[token] = target
    return table


def build_token_table(plan: TargetPlan) -> dict[str, tuple[str, str]]:
    """``{token: (role_key, network_key)}``: short, long and alias spellings, exact lookup.

    Raises :class:`TokenSpellingError` when one spelling would name two different pairs (V8).
    """
    return _table_from_entries(_token_entries((s.role_key for s in plan.specs), plan.networks))


def compute_plan_hash(plan: TargetPlan) -> str:
    """SHA-256 of the canonical JSON of the plan, without ``plan_hash`` and ``network_source``.

    It covers specs and networks and never subnets, hints or addresses (none are in the model).
    """
    payload = plan.model_dump(mode="json", exclude={"plan_hash", "network_source"})
    # Unset identity fields stay out of the payload so plans without intel keep their hash.
    for spec_payload in payload.get("specs", []):
        if not spec_payload.get("software_identity"):
            spec_payload.pop("software_identity", None)
        if spec_payload.get("software_version") is None:
            spec_payload.pop("software_version", None)
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------------------
# Structure self-check (V2 to V8 and V10 of the validator, local copy for the planner)
# --------------------------------------------------------------------------------------


def baseline_structure_violations(
    role_keys: Collection[str], networks: Sequence[NetworkSpec], max_networks: int
) -> list[str]:
    """Structure check the planner runs on its own output (rules V2 to V8 and V10).

    Delegates to the validator's checks, the single implementation of those rules. Each
    violation reads ``"V<n> <name>: <detail>"``. The import is local because the validator
    module imports this one at load time.
    """
    from app.services.environment.network_plan_validator import (
        format_failure,
        role_structure_violations,
    )

    return [format_failure(f) for f in role_structure_violations(role_keys, networks, max_networks)]


# --------------------------------------------------------------------------------------
# RuleNetworkPlanner: planNetworks (baseline and fallback) and prune
# --------------------------------------------------------------------------------------


def _tier_key(own: Sequence[str]) -> str:
    return own[0][:_TIER_KEY_ROLE_CHARS] + "_tier"


class RuleNetworkPlanner:
    """Deterministic network segmentation. Never reads agent output, never touches subnets."""

    def __init__(self, max_networks: int | None = None) -> None:
        self._max_networks = max_networks

    @property
    def max_networks(self) -> int:
        if self._max_networks is not None:
            return self._max_networks
        return get_settings().max_target_networks_per_run

    def plan(
        self,
        specs: Sequence[TargetSpec],
        technique_tactics: Mapping[str, Sequence[str]],
        hints: NetworkHints,
    ) -> list[NetworkSpec]:
        """The ``planNetworks`` algorithm of the design (rule table, no I/O)."""
        roles = sorted({s.role_key for s in specs})
        if not roles:
            return []
        if len(roles) == 1:
            return [self._shared(roles, "single_target")]

        segmentation = set(hints.segmentation_tactics)
        triggers = {
            tid: sorted(set(tactics) & segmentation)
            for tid, tactics in technique_tactics.items()
            if set(tactics) & segmentation
        }
        depth_of = {r: hints.depth_of(r) for r in roles}
        distinct = sorted(set(depth_of.values()))

        if not triggers:
            return [self._shared(roles, "no_segmentation_signal")]
        if len(distinct) == 1:
            return [self._shared(roles, "single_depth")]

        cap = max(self.max_networks - 1, 0)
        rank_of = {d: min(i, cap) for i, d in enumerate(distinct)}
        tiers: dict[int, list[str]] = {}
        for role in roles:
            tiers.setdefault(rank_of[depth_of[role]], []).append(role)
        trigger_signals = self._trigger_signals(triggers)
        networks: list[NetworkSpec] = []
        for d in range(max(tiers) + 1):
            own = sorted(tiers[d])
            previous = tiers.get(d - 1, []) if d > 0 else []
            networks.append(
                NetworkSpec(
                    network_key=_tier_key(own),
                    member_roles=sorted(set(own) | set(previous)),
                    attacker_reachable=d == 0,
                    depth=d,
                    rationale=_clean_text(
                        f"tier {d} of {len(tiers)}: {self._signals_summary(triggers, own)}"
                    ),
                    signals=trigger_signals,
                )
            )

        violations = baseline_structure_violations(roles, networks, self.max_networks)
        if violations:
            return [self._shared(roles, "fallback_single_network: " + "; ".join(violations))]
        return networks

    def prune(
        self,
        baseline: Sequence[NetworkSpec],
        dropped_roles: Sequence[str],
        issued_tokens: Mapping[str, tuple[str, str]],
        role_keys: Collection[str] | None = None,
    ) -> list[NetworkSpec]:
        """Prune-only, token-safe fallback after the refinement (Limit I-2).

        Removes the dropped roles, drops networks left without a member, keeps every key and the
        membership of the surviving roles, and collapses to ``main`` (with every earlier key as an
        alias) when the result fails the structure rules or would orphan an issued token.
        """
        dropped = set(dropped_roles)
        pruned: list[NetworkSpec] = []
        for net in baseline:
            members = sorted(set(net.member_roles) - dropped)
            if members:
                pruned.append(net.model_copy(update={"member_roles": members}, deep=True))
        remaining = (
            sorted(set(role_keys) - dropped)
            if role_keys is not None
            else sorted({r for n in pruned for r in n.member_roles})
        )
        if not pruned:
            return []

        # The lowest surviving depth becomes the attacker-facing tier.
        shift = min(n.depth for n in pruned)
        pruned = _sorted_networks(
            n.model_copy(update={"depth": n.depth - shift, "attacker_reachable": n.depth == shift})
            for n in pruned
        )

        violations = baseline_structure_violations(remaining, pruned, self.max_networks)
        orphaned = [
            token
            for token, (role, key) in issued_tokens.items()
            if role not in dropped
            and not any(
                role in n.member_roles and (n.network_key == key or key in n.aliases)
                for n in pruned
            )
        ]
        if not violations and not orphaned:
            return pruned

        earlier = sorted(
            {n.network_key for n in baseline} | {a for n in baseline for a in n.aliases}
        )
        reason = "; ".join(violations) or "issued token would not resolve"
        return [
            self._shared(
                remaining,
                "fallback_single_network: " + reason,
                aliases=[k for k in earlier if k != BASELINE_NETWORK_KEY],
            )
        ]

    @staticmethod
    def _shared(roles: Sequence[str], rationale: str, aliases: Sequence[str] = ()) -> NetworkSpec:
        return NetworkSpec(
            network_key=BASELINE_NETWORK_KEY,
            member_roles=sorted(roles),
            attacker_reachable=True,
            depth=0,
            rationale=_clean_text(rationale),
            aliases=sorted(aliases),
        )

    @staticmethod
    def _signals_summary(triggers: Mapping[str, Sequence[str]], own: Sequence[str]) -> str:
        tactics = sorted({t for ts in triggers.values() for t in ts})
        return f"roles {','.join(own)}; segmentation tactics {','.join(tactics)}"

    @staticmethod
    def _trigger_signals(triggers: Mapping[str, Sequence[str]]) -> list[TargetSignal]:
        signals = [
            TargetSignal(
                source=SignalSource.STIX_PLATFORM,
                technique_id=tid,
                value=f"tactic:{tactic}",
                served=True,
            )
            for tid, tactics in sorted(triggers.items())
            for tactic in tactics
        ]
        return signals[:_MAX_TRIGGER_SIGNALS]


# --------------------------------------------------------------------------------------
# Step to target mapping (Decision B)
# --------------------------------------------------------------------------------------


def map_steps(
    step_arguments: Sequence[StepArgumentView], plan: TargetPlan
) -> tuple[list[StepTarget], list[StepDiscard]]:
    """The ``mapSteps`` algorithm: every step lands in ``step_targets`` or in ``discards``."""
    table = build_token_table(plan)
    step_targets: list[StepTarget] = []
    discards: list[StepDiscard] = []
    for step in step_arguments:
        step_id = str(step.id)
        tokens = TARGET_TOKEN_RE.findall(step.command or "")
        unknown = [t for t in tokens if t not in table]
        if unknown:
            discards.append(StepDiscard(step_id, "unknown_target_role", tuple(unknown)))
            continue
        ordered = _dedupe(table[t][0] for t in tokens)
        if not ordered:
            step_targets.append(StepTarget(step_id=step_id))
        else:
            step_targets.append(
                StepTarget(
                    step_id=step_id,
                    primary_role=ordered[0],
                    secondary_roles=ordered[1:],
                    tokens=list(tokens),
                )
            )
    return step_targets, discards


# --------------------------------------------------------------------------------------
# Seed and refine
# --------------------------------------------------------------------------------------

# Reason code -> (target kind, confidence). Codes that create a target.
_SERVED_REASONS: dict[str, tuple[TargetKind, Literal["high", "low"]]] = {
    "linux_platform": (TargetKind.LINUX_HOST, "high"),
    "container_platform": (TargetKind.CONTAINER_RUNTIME_HOST, "high"),
    "platform_data_missing": (TargetKind.LINUX_HOST, "low"),
    "platform_unknown_linux_family": (TargetKind.LINUX_HOST, "low"),
    "network_device": (TargetKind.NETWORK_DEVICE, "high"),
    "cloud_service": (TargetKind.CLOUD_SERVICE, "high"),
}
# No Docker Linux container can satisfy these: recorded as unserved signals.
_UNSERVED_REASONS = frozenset({"hypervisor", "windows_only", "macos_only", "no_linux_platform"})
# The technique happens outside the target: no contribution at all.
_NO_CONTRIBUTION_REASONS = frozenset({"pre_platform", "social_engineering", "off_target_tactic"})
_LINUX_KINDS = frozenset({TargetKind.LINUX_HOST, TargetKind.CONTAINER_RUNTIME_HOST})
_SERVED_PLATFORMS = frozenset({"linux", "containers"})
# Reason assumed for a technique with no stored verdict (the classifier's own unknown-data code).
_MISSING_VERDICT_REASON = "platform_data_missing"

_INSTALL_RE = re.compile(
    r"\b(?:apt-get|apt|yum|dnf)\s+(?:-\S+\s+)*install\s+([^&;|\n]+)"
    r"|\bapk\s+(?:-\S+\s+)*add\s+([^&;|\n]+)"
)
_PACKAGE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.+\-]{0,63}$")
_MAX_SERVICE_TEXT = 200
_SERVICE_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


@dataclass(frozen=True)
class _SeedInputs:
    platforms: dict[str, list[str]]
    tactics: dict[str, list[str]]
    reasons: dict[str, str]


class RuleTargetPlanner:
    """Seed and refine of the Target_Plan from deterministic signals (Decisions A and B)."""

    def __init__(
        self,
        target_hints: TargetHints | None = None,
        network_hints: NetworkHints | None = None,
        network_planner: RuleNetworkPlanner | None = None,
    ) -> None:
        self._target_hints = target_hints
        self._network_hints = network_hints
        self._network_planner = network_planner or RuleNetworkPlanner()

    @property
    def target_hints(self) -> TargetHints:
        return self._target_hints or load_target_hints()

    @property
    def network_hints(self) -> NetworkHints:
        return self._network_hints or load_network_hints()

    # ---- seed -------------------------------------------------------------------------

    def seed(self, session: Session, run_id: int, technique_set: list[str]) -> TargetPlan:
        run = session.get(AgentRun, run_id)
        if run is None:
            raise ValueError(f"run {run_id} does not exist")
        ids = sorted({t.strip() for t in technique_set if t and t.strip()})
        inputs = self._load_inputs(session, run.campaign_id, ids)
        return self.seed_from_signals(run_id, ids, inputs.platforms, inputs.tactics, inputs.reasons)

    def seed_from_signals(
        self,
        run_id: int,
        technique_ids: Sequence[str],
        platforms: Mapping[str, Sequence[str]],
        tactics: Mapping[str, Sequence[str]],
        reasons: Mapping[str, str],
    ) -> TargetPlan:
        """Pure part of the seed: the same inputs always give the same plan and hash."""
        ids = sorted(set(technique_ids))
        hints = self.target_hints
        unserved: list[TargetSignal] = []
        # role key -> (kind, technique id -> reason code)
        contributors: dict[str, dict[str, str]] = {}
        hinted_groups: dict[str, set[str]] = {}
        linux_like: dict[str, str] = {}
        for tid in ids:
            reason = reasons.get(tid) or _MISSING_VERDICT_REASON
            if reason in _NO_CONTRIBUTION_REASONS:
                continue
            served = _SERVED_REASONS.get(reason)
            if served is None:  # unserved or an unknown code (conservative)
                unserved.append(
                    TargetSignal(
                        source=SignalSource.EMULABILITY_REASON,
                        technique_id=tid,
                        value=reason,
                        served=False,
                    )
                )
                continue
            kind = served[0]
            if kind in _LINUX_KINDS:
                linux_like[tid] = reason
                for group in hints.groups_for(tid):
                    contributors.setdefault(group, {})[tid] = reason
                    hinted_groups.setdefault(group, set()).add(tid)
            else:
                contributors.setdefault(kind.value, {})[tid] = reason
        if not hinted_groups and linux_like:
            contributors[_HOST_ROLE] = dict(linux_like)

        specs = [
            self._build_spec(role, by_technique, platforms, hinted_groups.get(role, set()))
            for role, by_technique in sorted(contributors.items())
        ]
        technique_tactics = {tid: sorted(set(tactics.get(tid, ()))) for tid in ids}
        networks = self._network_planner.plan(specs, technique_tactics, self.network_hints)
        plan = TargetPlan(
            run_id=run_id,
            stage="seed",
            specs=specs,
            networks=_sorted_networks(networks),
            network_source="rules_baseline",
            unserved_signals=_unique_signals(unserved),
            network_notes=self._notes(networks),
        )
        return plan.with_hash()

    @staticmethod
    def _notes(networks: Sequence[NetworkSpec]) -> list[str]:
        return [n.rationale for n in networks if n.rationale.startswith("fallback_single_network")]

    @staticmethod
    def _build_spec(
        role: str,
        by_technique: Mapping[str, str],
        platforms: Mapping[str, Sequence[str]],
        hinted: set[str],
    ) -> TargetSpec:
        kinds = {_SERVED_REASONS[r][0] for r in by_technique.values()}
        kind = kinds.pop() if len(kinds) == 1 else TargetKind.LINUX_HOST
        confidence: Literal["high", "low"] = (
            "high" if any(_SERVED_REASONS[r][1] == "high" for r in by_technique.values()) else "low"
        )
        signals: list[TargetSignal] = []
        for tid, reason in by_technique.items():
            signals.append(
                TargetSignal(
                    source=SignalSource.EMULABILITY_REASON,
                    technique_id=tid,
                    value=reason,
                    served=True,
                )
            )
            signals.extend(
                TargetSignal(
                    source=SignalSource.STIX_PLATFORM,
                    technique_id=tid,
                    value=platform,
                    served=platform.strip().lower() in _SERVED_PLATFORMS,
                )
                for platform in platforms.get(tid, ())
            )
            if tid in hinted:
                signals.append(
                    TargetSignal(
                        source=SignalSource.TECHNIQUE_HINT,
                        technique_id=tid,
                        value=role,
                        served=True,
                    )
                )
        return TargetSpec(
            role_key=role,
            kind=kind,
            services=[role] if hinted else [],
            technique_ids=sorted(by_technique),
            signals=_unique_signals(signals),
            confidence=confidence,
        )

    @staticmethod
    def _load_inputs(session: Session, campaign_id: str, ids: list[str]) -> _SeedInputs:
        if not ids:
            return _SeedInputs({}, {}, {})
        stix_campaign = session.execute(
            select(StixCampaign)
            .join(StixPackage, StixPackage.id == StixCampaign.package_id)
            .where(
                or_(StixCampaign.curated_slug == campaign_id, StixCampaign.stix_id == campaign_id)
            )
            .order_by(StixPackage.downloaded_at.desc(), StixPackage.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        package_id: int | None = None
        platforms: dict[str, list[str]] = {}
        tactics: dict[str, set[str]] = {}
        if stix_campaign is not None:
            package_id = stix_campaign.package_id
            rows = session.execute(
                select(
                    StixCampaignTechnique.technique_id,
                    StixCampaignTechnique.platforms,
                    StixCampaignTechnique.tactic,
                ).where(
                    StixCampaignTechnique.campaign_id == stix_campaign.id,
                    StixCampaignTechnique.technique_id.in_(ids),
                )
            ).all()
            for tid, row_platforms, tactic in rows:
                if row_platforms:
                    platforms[tid] = [str(p) for p in row_platforms]
                if tactic:
                    tactics.setdefault(tid, set()).update(_split_tactics(tactic))
        if package_id is None:
            package = session.execute(
                select(StixPackage)
                .order_by(StixPackage.downloaded_at.desc(), StixPackage.id.desc())
                .limit(1)
            ).scalar_one_or_none()
            package_id = package.id if package is not None else None
        reasons: dict[str, str] = {}
        if package_id is not None:
            for tid, row_platforms, row_tactics in session.execute(
                select(
                    StixTechnique.technique_id, StixTechnique.platforms, StixTechnique.tactics
                ).where(StixTechnique.package_id == package_id, StixTechnique.technique_id.in_(ids))
            ).all():
                if row_platforms and tid not in platforms:
                    platforms[tid] = [str(p) for p in row_platforms]
                for tactic in row_tactics or []:
                    tactics.setdefault(tid, set()).update(_split_tactics(str(tactic)))
            for tid, reason in session.execute(
                select(TechniqueEmulability.technique_id, TechniqueEmulability.reason_code).where(
                    TechniqueEmulability.package_id == package_id,
                    TechniqueEmulability.technique_id.in_(ids),
                )
            ).all():
                if reason:
                    reasons[tid] = reason
        return _SeedInputs(
            platforms=platforms,
            tactics={tid: sorted(values) for tid, values in tactics.items()},
            reasons=reasons,
        )

    # ---- refine -----------------------------------------------------------------------

    def refine(
        self,
        seed: TargetPlan,
        params: EnvironmentParameters,
        step_arguments: Sequence[StepArgumentView],
    ) -> TargetPlan:
        """Enrich specs, fill ``step_ids``, drop unused roles and prune the baseline networks.

        Never adds a role and never re-segments: the networks are only pruned (token-safe).
        """
        step_targets, _discards = map_steps(step_arguments, seed)
        used_by_role: dict[str, list[str]] = {s.role_key: [] for s in seed.specs}
        ports_by_role: dict[str, set[int]] = {s.role_key: set() for s in seed.specs}
        commands = {str(s.id): s.command or "" for s in step_arguments}
        for step in step_targets:
            for role in [step.primary_role, *step.secondary_roles]:
                if role in used_by_role:
                    used_by_role[role].append(step.step_id)
            if step.primary_role in ports_by_role:
                ports_by_role[step.primary_role].update(extract_ports(commands.get(step.step_id)))

        services: dict[str, list[str]] = {s.role_key: [] for s in seed.specs}
        packages: dict[str, list[str]] = {s.role_key: [] for s in seed.specs}
        extra_signals: dict[str, list[TargetSignal]] = {s.role_key: [] for s in seed.specs}
        identities: dict[str, list[str]] = {s.role_key: [] for s in seed.specs}
        versions: dict[str, str | None] = {s.role_key: None for s in seed.specs}
        for service in params.services:
            role = self._role_for_service(seed.specs, service.origin_technique, service.description)
            description = _clean_text(service.description)[:_MAX_SERVICE_TEXT]
            identity = getattr(service, "software_identity", None)
            if role is not None and isinstance(identity, str) and identity.strip():
                identities[role].append(_clean_text(identity)[:_MAX_SERVICE_TEXT])
                version = getattr(service, "software_version", None)
                if versions[role] is None and isinstance(version, str) and version.strip():
                    versions[role] = _clean_text(version)[:_MAX_SERVICE_TEXT]
            if role is not None and description:
                services[role].append(description)
                extra_signals[role].append(
                    TargetSignal(
                        source=SignalSource.ENVIRONMENT_PARAMETERS,
                        technique_id=service.origin_technique,
                        value=description,
                        served=True,
                    )
                )
        for host in params.hosts:
            role = self._role_for_text(seed.specs, host.label)
            if role is None:
                continue
            for command in host.vulnerabilities:
                packages[role].extend(_package_names(command))

        # Drop roles that no step uses, but only when there are steps to judge by.
        dropped = (
            sorted(role for role, steps in used_by_role.items() if not steps)
            if step_arguments
            else []
        )
        kept: list[TargetSpec] = []
        for spec in seed.specs:
            if spec.role_key in dropped:
                continue
            role = spec.role_key
            ports = sorted(set(spec.ports) | ports_by_role[role])
            merged_services = _dedupe([*spec.services, *services[role]])
            requirements = {
                (r.kind, r.name): r
                for r in [
                    *spec.requirements,
                    # Only identifier-like names are concrete services. Free-text
                    # descriptions and the role key itself (a category hint such as
                    # "web", not an installable unit) stay in ``services`` for the
                    # image search and in the signals.
                    *(
                        Requirement(kind="service", name=s)
                        for s in merged_services
                        if s != role and _SERVICE_IDENT_RE.fullmatch(s)
                    ),
                    *(Requirement(kind="port", name=f"{p}/tcp") for p in ports),
                    *(Requirement(kind="package", name=p) for p in sorted(set(packages[role]))),
                ]
            }
            signals = [*spec.signals, *extra_signals[role]]
            if used_by_role[role]:
                signals.append(
                    TargetSignal(
                        source=SignalSource.STEP_ARGUMENTS,
                        value=token_spelling(role),
                        served=True,
                    )
                )
            kept.append(
                spec.model_copy(
                    update={
                        "services": merged_services,
                        "ports": ports,
                        "requirements": [requirements[k] for k in sorted(requirements)],
                        "step_ids": _dedupe(used_by_role[role]),
                        "signals": _unique_signals(signals),
                        "software_identity": _dedupe([*spec.software_identity, *identities[role]]),
                        "software_version": spec.software_version or versions[role],
                    }
                )
            )

        issued = {
            token: target
            for token, target in build_token_table(seed).items()
            if any(token in st.tokens for st in step_targets)
        }
        networks = self._network_planner.prune(
            seed.networks, dropped, issued, role_keys=[s.role_key for s in kept]
        )
        kept_roles = {s.role_key for s in kept}
        step_targets = [
            st for st in step_targets if st.primary_role is None or st.primary_role in kept_roles
        ]
        final = seed.model_copy(
            update={
                "stage": "final",
                "specs": sorted(kept, key=lambda s: s.role_key),
                "networks": _sorted_networks(networks),
                "network_source": "rules_baseline",
                "step_targets": step_targets,
                "dropped_roles": sorted(set(seed.dropped_roles) | set(dropped)),
                "network_notes": self._notes(networks),
            }
        )
        return final.with_hash()

    @staticmethod
    def _role_for_text(specs: Sequence[TargetSpec], text: str) -> str | None:
        """The one role named by a word of the text; the only role when the plan has one."""
        if len(specs) == 1:
            return specs[0].role_key
        words = set(re.split(r"[^a-z0-9]+", text.lower()))
        matches = [s.role_key for s in specs if s.role_key in words]
        return matches[0] if len(matches) == 1 else None

    def _role_for_service(
        self, specs: Sequence[TargetSpec], origin_technique: str | None, description: str
    ) -> str | None:
        if origin_technique:
            owners = [s.role_key for s in specs if origin_technique in s.technique_ids]
            if len(owners) == 1:
                return owners[0]
        return self._role_for_text(specs, description)


def _split_tactics(value: str) -> list[str]:
    return [t.strip().lower() for t in value.split(",") if t.strip()]


def _package_names(command: str) -> list[str]:
    names: list[str] = []
    for match in _INSTALL_RE.finditer(command or ""):
        chunk = match.group(1) or match.group(2) or ""
        names.extend(
            token
            for token in chunk.split()
            if not token.startswith("-") and _PACKAGE_NAME_RE.match(token)
        )
    return names
