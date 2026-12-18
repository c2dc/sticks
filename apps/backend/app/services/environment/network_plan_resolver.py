"""Network plan resolver: asks the agent, lets the validator decide, falls back to the rules.

Decision J: the agent proposes and a deterministic gate decides. This module is
**unprivileged**: it cannot create an ``ApprovedNetworkPlan`` (only
``NetworkPlanValidator.approve`` can) and it never interprets a proposal. It holds:

* :class:`DefaultReservedContextReader`: assembles the :class:`ReservedContext` from the
  settings constants, the ``target_network_leases`` table and the live Docker state. Any error
  gives ``verifiable=False`` and the reader never raises.
* :class:`NetworkPlanAudit`: writes the ``network_plan_proposal`` and ``network_plan_validation``
  Phase_Log entries and the Run_Manifest ``targets.network_plan`` section. Best effort: an audit
  failure is logged and never changes the result.
* :class:`NetworkPlanResolver`: the ``resolveNetworkPlan`` and ``useRules`` algorithms of the
  design. The deterministic plan is approved first, the agent is called at most
  ``1 + max_repair_attempts`` times, and only a plan returned by ``validator.approve`` is returned.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.domain import AgentRun, TargetNetworkLease
from app.services.ai.llm_failure import classify_llm_failure
from app.services.ai.phase_log import PhaseLogRecorder, redact
from app.services.containment.docker_engine_query import (
    DockerEngineQuery,
    DockerObjectNotFound,
    DockerSdkEngineQuery,
)
from app.services.environment.lab_topology import (
    ATTACKER_PLANE_SUBNET,
    CALDERA_MGMT_SUBNET,
    LEGACY_SUBNETS,
    TARGET_NETWORK_POOL,
    TARGET_NETWORK_PREFIX,
    LeaseState,
)
from app.services.environment.network_plan_proposer import (
    PROPOSAL_DISABLED,
    PROPOSAL_MALFORMED,
    LabeledRange,
    NetworkPlanProposer,
    PromptRanges,
    ProposalInputs,
    ProposalResult,
    RepairHint,
)
from app.services.environment.network_plan_validator import (
    ApprovedNetworkPlan,
    NetworkPlanValidator,
    PlanInputs,
    ReservedContext,
    RuleFailure,
    ValidationOutcome,
    proposal_from_networks,
)
from app.services.environment.target_plan import (
    NetworkSpec,
    RuleNetworkPlanner,
    StepArgumentView,
    TargetPlan,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.services.ai.run_state import RunStateStore

logger = logging.getLogger(__name__)

__all__ = [
    "APP_NETWORK_NAME",
    "DefaultReservedContextReader",
    "NetworkPlanAudit",
    "NetworkPlanInvalid",
    "NetworkPlanResolver",
    "ProposalSignals",
    "ReservedContextReader",
    "ResolvedNetworkPlan",
]

APP_NETWORK_NAME = "sticks-app-network"

FALLBACK_DISABLED = "proposer_disabled"
FALLBACK_MALFORMED = "proposal_malformed"
FALLBACK_REJECTED = "proposal_rejected"
FALLBACK_UNAVAILABLE_PREFIX = "proposal_unavailable:"
FALLBACK_REPLAY_REJECTED = "replay_rejected"

_LIVE_LEASE_STATES = (LeaseState.ACTIVE.value, LeaseState.QUARANTINED.value)
_MAX_ERROR_CHARS = 300
_MAX_RAW_TEXT_CHARS = 20000

SessionFactory = Callable[[], Session]


# --------------------------------------------------------------------------------------
# Public value types
# --------------------------------------------------------------------------------------


class ReservedContextReader(Protocol):
    def read(self, run_id: int) -> ReservedContext:
        """Never raises: any failure yields ``verifiable=False``."""
        ...


@dataclass(frozen=True)
class ProposalSignals:
    """The signals shown to the agent (the part of :class:`ProposalInputs` the plan lacks)."""

    platforms: Sequence[str] = ()
    tactics: Mapping[str, Sequence[str]] = field(default_factory=dict)
    reason_codes: Mapping[str, str] = field(default_factory=dict)
    technique_hints: Mapping[str, Sequence[str]] = field(default_factory=dict)
    environment_parameters: Mapping[str, Any] = field(default_factory=dict)
    step_arguments: Sequence[StepArgumentView] = ()


@dataclass(frozen=True)
class ResolvedNetworkPlan:
    plan: ApprovedNetworkPlan
    source: Literal["agent", "rules"]
    fallback_reason: str | None  # None when the agent plan (or a replayed plan) was approved
    attempts: int  # model calls made (0, 1 or 2)
    proposal_sha256: str | None  # raw reply of the last received proposal, if any
    replayed: bool = False


class NetworkPlanInvalid(RuntimeError):
    """Even the deterministic plan could not be approved."""

    def __init__(self, failures: Sequence[RuleFailure]) -> None:
        self.failures: tuple[RuleFailure, ...] = tuple(failures)
        names = ", ".join(f"{f.rule} {f.name}" for f in self.failures) or "no rule detail"
        super().__init__(f"network plan rejected by the validator: {names}")


# --------------------------------------------------------------------------------------
# Context reader
# --------------------------------------------------------------------------------------


def _context(
    *,
    app_network: tuple[ipaddress.IPv4Network, ...] = (),
    leased: tuple[ipaddress.IPv4Network, ...] = (),
    live: frozenset[ipaddress.IPv4Network] = frozenset(),
    verifiable: bool,
) -> ReservedContext:
    return ReservedContext(
        pool=TARGET_NETWORK_POOL,
        attacker_plane=ATTACKER_PLANE_SUBNET,
        caldera_mgmt=CALDERA_MGMT_SUBNET,
        legacy=tuple(sorted(LEGACY_SUBNETS, key=_net_order)),
        app_network=app_network,
        leased=leased,
        live=live,
        verifiable=verifiable,
    )


def _net_order(network: ipaddress.IPv4Network) -> tuple[int, int]:
    return (int(network.network_address), network.prefixlen)


def _parse_v4(text: str) -> ipaddress.IPv4Network | None:
    """An IPv4 network, ``None`` for IPv6. Raises ``ValueError`` for an unreadable value."""
    network = ipaddress.ip_network(text, strict=False)
    return network if isinstance(network, ipaddress.IPv4Network) else None


class DefaultReservedContextReader:
    """Reads the ranges in use from settings constants, the database and the Docker Engine."""

    def __init__(
        self,
        session_factory: SessionFactory,
        docker_query: DockerEngineQuery | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._docker = docker_query

    def read(self, run_id: int) -> ReservedContext:
        try:
            return self._read()
        except Exception:  # noqa: BLE001 - the reader never raises; unverifiable is the answer
            logger.warning("ReservedContextReader could not read the ranges (run %s).", run_id)
            return _context(verifiable=False)

    def _read(self) -> ReservedContext:
        with self._session_factory() as session:
            rows = session.execute(
                select(TargetNetworkLease.subnet).where(
                    TargetNetworkLease.state.in_(_LIVE_LEASE_STATES)
                )
            ).scalars()
            leased = {n for n in (_parse_v4(subnet) for subnet in rows) if n is not None}

        docker = self._docker or DockerSdkEngineQuery.from_env()
        live = {n for n in (_parse_v4(s) for s in docker.list_subnets_in_use()) if n is not None}
        try:
            app_state = docker.inspect_network(APP_NETWORK_NAME)
        except DockerObjectNotFound:
            app_subnets: set[ipaddress.IPv4Network] = set()  # no such network, no such range
        else:
            app_subnets = {n for n in (_parse_v4(s) for s in app_state.subnets) if n is not None}
        return _context(
            app_network=tuple(sorted(app_subnets, key=_net_order)),
            leased=tuple(sorted(leased, key=_net_order)),
            live=frozenset(live),
            verifiable=True,
        )


# --------------------------------------------------------------------------------------
# Audit
# --------------------------------------------------------------------------------------


def _sha256_json(payload: object) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _context_summary(ctx: ReservedContext) -> dict[str, Any]:
    ranges = {
        "pool": str(ctx.pool),
        "attacker_plane": str(ctx.attacker_plane),
        "caldera_mgmt": str(ctx.caldera_mgmt),
        "legacy": sorted(str(n) for n in ctx.legacy),
        "app_network": sorted(str(n) for n in ctx.app_network),
        "leased": sorted(str(n) for n in ctx.leased),
        "live": sorted(str(n) for n in ctx.live),
        "verifiable": ctx.verifiable,
    }
    return {
        "verifiable": ctx.verifiable,
        "leased": len(ctx.leased),
        "live": len(ctx.live),
        "sha256": _sha256_json(ranges),
    }


def _failure_json(failure: RuleFailure) -> dict[str, Any]:
    return {
        "rule": failure.rule,
        "name": failure.name,
        "network_key": failure.network_key,
        "detail": failure.detail,
    }


def _baseline_hash(baseline: Sequence[NetworkSpec]) -> str:
    return _sha256_json([n.model_dump(mode="json") for n in baseline])


class NetworkPlanAudit:
    """Writes the audit trail of the network plan. Best effort: it never raises."""

    def __init__(
        self,
        recorder: PhaseLogRecorder | None = None,
        *,
        store: RunStateStore | None = None,
        session_factory: SessionFactory | None = None,
    ) -> None:
        self._recorder = recorder
        self._store = store
        self._session_factory = session_factory

    # ----- Phase_Log ------------------------------------------------------------------

    def proposal(
        self,
        attempt: int,
        kind: str,
        status: Literal["received", "unavailable", "malformed"],
        *,
        result: ProposalResult | None = None,
        cause_code: str | None = None,
        error: str | None = None,
        raw_text: str | None = None,
    ) -> None:
        """One ``network_plan_proposal`` entry per model call or failed attempt."""
        fields: dict[str, Any] = {
            "attempt": attempt,
            "kind": kind,
            "status": status,
            "llm_profile": result.profile if result else "",
            "llm_model": result.model if result else "",
            "prompt_version": result.prompt_version if result else "",
            "input_sha256": result.input_sha256 if result else "",
            "raw_sha256": result.output_sha256 if result else "",
        }
        if status == "received" and result is not None and result.proposal is not None:
            fields["proposal"] = result.proposal.raw
        if status == "unavailable":
            fields["cause_code"] = cause_code
        if status == "malformed":
            fields["error"] = (error or "")[:_MAX_ERROR_CHARS]
            fields["raw_text"] = (raw_text or "")[:_MAX_RAW_TEXT_CHARS]
        self._record("network_plan_proposal", fields)

    def validation(
        self,
        attempt: int,
        origin: str,
        outcome: ValidationOutcome,
        ctx: ReservedContext,
        *,
        repair_follows: bool = False,
    ) -> None:
        """One ``network_plan_validation`` entry per validator call (attempt 0: the rules plan)."""
        self._record(
            "network_plan_validation",
            {
                "attempt": attempt,
                "origin": origin,
                "verdict": "approved" if outcome.plan is not None else "rejected",
                "failed_rules": [_failure_json(f) for f in outcome.failures],
                "repair_follows": repair_follows,
                "evaluated": list(outcome.evaluated),
                "context": _context_summary(ctx),
            },
        )

    def final(
        self,
        run_id: int,
        *,
        source: Literal["agent", "rules", "none"],
        fallback_used: bool,
        fallback_reason: str | None = None,
        attempts: int = 0,
        plan: ApprovedNetworkPlan | None = None,
        failures: Sequence[RuleFailure] = (),
        baseline: Sequence[NetworkSpec] = (),
        proposal_sha256: str | None = None,
        replayed: bool = False,
    ) -> None:
        """The final ``network_plan_validation`` entry and the manifest ``network_plan`` section."""
        baseline_hash = _baseline_hash(baseline)
        entry: dict[str, Any] = {
            "attempt": attempts,
            "origin": plan.source if plan is not None else "rules",
            "final": True,
            "verdict": "approved" if plan is not None else "rejected",
            "failed_rules": [_failure_json(f) for f in failures],
            "repair_follows": False,
            "source": source,
            "fallback_used": fallback_used,
            "fallback_reason": fallback_reason,
            "replayed": replayed,
            "baseline_plan_hash": baseline_hash,
            "approved_plan_sha256": plan.plan_sha256 if plan is not None else None,
        }
        if plan is not None:
            entry["networks"] = [
                {
                    "network_key": n.network_key,
                    "members": list(n.member_roles),
                    "attacker_reachable": n.attacker_reachable,
                    "depth": n.depth,
                    "hint_cidr": (
                        str(plan.subnet_hints[n.network_key])
                        if n.network_key in plan.subnet_hints
                        else None
                    ),
                }
                for n in plan.networks
            ]
        self._record("network_plan_validation", entry)
        if plan is not None:
            self._write_manifest(
                run_id,
                {
                    "source": source,
                    "fallback_reason": fallback_reason,
                    "attempts": attempts,
                    "proposal_sha256": proposal_sha256,
                    "baseline_plan_hash": baseline_hash,
                    "approved_plan_sha256": plan.plan_sha256,
                    "approved_networks": [n.model_dump(mode="json") for n in plan.networks],
                },
            )

    def _record(self, entry_type: str, fields: dict[str, Any]) -> None:
        if self._recorder is None:
            return
        try:
            self._recorder.record(entry_type, **redact(fields))
        except Exception:
            logger.exception("NetworkPlanAudit could not record %s", entry_type)

    # ----- Run_Manifest ---------------------------------------------------------------

    def _manifest_store(self) -> RunStateStore:
        if self._store is None:
            from app.services.ai.run_state import RunStateStore

            self._store = RunStateStore()
        return self._store

    def _write_manifest(self, run_id: int, section: dict[str, Any]) -> None:
        # ``patch_manifest_targets`` writes the ``plan_hash``, ``specs`` and ``networks``
        # sub-keys only; ``network_plan`` goes through the same store call it uses.
        try:
            self._manifest_store().patch_targets(run_id, {"network_plan": section})
        except Exception:
            logger.exception("NetworkPlanAudit could not write the manifest of run %s", run_id)

    def stored_networks(self, run_id: int) -> list[NetworkSpec] | None:
        """The approved networks already in the Run_Manifest (replay), or ``None``."""
        if self._session_factory is None:
            return None
        try:
            with self._session_factory() as session:
                run = session.get(AgentRun, run_id)
                manifest = dict(run.manifest or {}) if run is not None else {}
            section = (manifest.get("targets") or {}).get("network_plan") or {}
            stored = section.get("approved_networks")
            if not isinstance(stored, list) or not stored:
                return None
            return [NetworkSpec.model_validate(item) for item in stored]
        except Exception:  # noqa: BLE001 - an unreadable stored plan is not a replay
            logger.warning("NetworkPlanAudit could not read the stored plan of run %s", run_id)
            return None


# --------------------------------------------------------------------------------------
# Resolver
# --------------------------------------------------------------------------------------


def _labeled(ranges: Sequence[ipaddress.IPv4Network], owner: str) -> tuple[LabeledRange, ...]:
    return tuple(LabeledRange(str(r), owner) for r in ranges)


def _prompt_ranges(ctx: ReservedContext) -> PromptRanges:
    reserved = (
        *_labeled([ctx.attacker_plane], "attacker_plane"),
        *_labeled([ctx.caldera_mgmt], "caldera_mgmt"),
        *_labeled(list(ctx.legacy), "legacy"),
        *_labeled(list(ctx.app_network), "app_network"),
    )
    return PromptRanges(
        pool=str(ctx.pool),
        prefix_length=TARGET_NETWORK_PREFIX,
        reserved=reserved,
        leased=_labeled(list(ctx.leased), "run_lease"),
        live=_labeled(sorted(ctx.live, key=_net_order), "docker_other"),
        status="ok" if ctx.verifiable else "unverifiable",
    )


def _parse_failure(error: str) -> RuleFailure:
    return RuleFailure("V1", "proposal_shape", None, error[:_MAX_ERROR_CHARS])


class NetworkPlanResolver:
    """Resolves the network plan of a Run. Only a validator-approved plan is returned."""

    def __init__(
        self,
        *,
        proposer: NetworkPlanProposer | None,
        validator: NetworkPlanValidator,
        rules: RuleNetworkPlanner,
        context_reader: ReservedContextReader,
        audit: NetworkPlanAudit,
        enabled: bool,
        max_repair_attempts: int = 1,
    ) -> None:
        self._proposer = proposer
        self._validator = validator
        self._rules = rules
        self._reader = context_reader
        self._audit = audit
        self._enabled = enabled
        self._max_repair = max(0, min(max_repair_attempts, 1))

    def resolve(
        self,
        run_id: int,
        plan: TargetPlan,
        baseline: Sequence[NetworkSpec],
        issued_tokens: Mapping[str, tuple[str, str]],
        signals: ProposalSignals,
    ) -> ResolvedNetworkPlan:
        roles = frozenset(spec.role_key for spec in plan.specs)
        max_networks = self._rules.max_networks

        # 1. The deterministic plan is approved FIRST: a safe plan exists before the agent runs.
        rules_networks = self._rules.prune(baseline, plan.dropped_roles, issued_tokens, roles)
        rules_inputs = PlanInputs(roles, dict(issued_tokens), max_networks, "rules")
        rules_ctx = self._read(run_id)
        rules_outcome = self._validator.approve(
            proposal_from_networks(rules_networks), rules_inputs, rules_ctx
        )
        self._audit.validation(0, "rules", rules_outcome, rules_ctx)

        # 2. Replay: reuse the stored approved structure, no hints, no model call.
        stored = self._audit.stored_networks(run_id)
        if stored is not None:
            replay_ctx = self._read(run_id)
            replay = self._validator.approve(
                proposal_from_networks(stored), rules_inputs, replay_ctx
            )
            self._audit.validation(0, "rules", replay, replay_ctx)
            if replay.plan is not None:
                self._audit.final(
                    run_id,
                    source=replay.plan.source,
                    fallback_used=False,
                    attempts=0,
                    plan=replay.plan,
                    baseline=baseline,
                    replayed=True,
                )
                return ResolvedNetworkPlan(replay.plan, replay.plan.source, None, 0, None, True)
            return self._use_rules(
                run_id, rules_outcome, FALLBACK_REPLAY_REJECTED, baseline, attempts=0, sha=None
            )

        if not self._enabled or self._proposer is None:
            return self._use_rules(
                run_id, rules_outcome, FALLBACK_DISABLED, baseline, attempts=0, sha=None
            )

        # 3. At most one proposal and one repair.
        hint: RepairHint | None = None
        last_reason = FALLBACK_REJECTED
        attempts = 0
        last_sha: str | None = None
        for attempt in range(1, 2 + self._max_repair):
            kind = "repair" if hint is not None else "main"
            prompt_ctx = self._read(run_id)  # advisory: shown to the agent
            inputs = ProposalInputs(
                run_id=run_id,
                specs=plan.specs,
                platforms=signals.platforms,
                tactics=signals.tactics,
                reason_codes=signals.reason_codes,
                technique_hints=signals.technique_hints,
                environment_parameters=signals.environment_parameters,
                step_arguments=signals.step_arguments,
                issued_tokens=dict(issued_tokens),
                baseline=baseline,
                ranges=_prompt_ranges(prompt_ctx),
                max_networks=max_networks,
            )
            try:
                result = self._proposer.propose(inputs, repair=hint)
            except Exception as exc:  # noqa: BLE001 - no proposal; the rules plan is already approved
                attempts += 1
                cause = classify_llm_failure(exc)
                self._audit.proposal(attempt, kind, "unavailable", cause_code=cause)
                return self._use_rules(
                    run_id,
                    rules_outcome,
                    FALLBACK_UNAVAILABLE_PREFIX + cause,
                    baseline,
                    attempts=attempts,
                    sha=last_sha,
                )

            failure = result.failure
            if failure is not None and failure.code == PROPOSAL_DISABLED:
                return self._use_rules(
                    run_id,
                    rules_outcome,
                    FALLBACK_DISABLED,
                    baseline,
                    attempts=attempts,
                    sha=last_sha,
                )
            attempts += 1
            if failure is not None and failure.code == PROPOSAL_MALFORMED:
                self._audit.proposal(
                    attempt,
                    kind,
                    "malformed",
                    result=result,
                    error=failure.error,
                    raw_text=failure.raw_text,
                )
                hint = RepairHint(attempt, (_parse_failure(failure.error),), failure.raw_text or "")
                last_reason = FALLBACK_MALFORMED
                continue
            if failure is not None or result.proposal is None:
                code = failure.code if failure is not None else "run_error"
                self._audit.proposal(attempt, kind, "unavailable", result=result, cause_code=code)
                return self._use_rules(
                    run_id,
                    rules_outcome,
                    FALLBACK_UNAVAILABLE_PREFIX + code,
                    baseline,
                    attempts=attempts,
                    sha=last_sha,
                )

            proposal = result.proposal
            last_sha = proposal.raw_sha256
            self._audit.proposal(attempt, kind, "received", result=result)
            # AUTHORITATIVE context: read again, after the model returned.
            ctx = self._read(run_id)
            outcome = self._validator.approve(
                proposal.raw, PlanInputs(roles, dict(issued_tokens), max_networks, "agent"), ctx
            )
            last_attempt = attempt == 1 + self._max_repair
            self._audit.validation(
                attempt,
                "agent",
                outcome,
                ctx,
                repair_follows=outcome.plan is None and not last_attempt,
            )
            if outcome.plan is not None:
                self._audit.final(
                    run_id,
                    source="agent",
                    fallback_used=False,
                    attempts=attempts,
                    plan=outcome.plan,
                    baseline=baseline,
                    proposal_sha256=proposal.raw_sha256,
                )
                return ResolvedNetworkPlan(
                    outcome.plan, "agent", None, attempts, proposal.raw_sha256
                )
            hint = RepairHint(attempt, outcome.failures, proposal.raw_text)
            last_reason = FALLBACK_REJECTED

        return self._use_rules(
            run_id, rules_outcome, last_reason, baseline, attempts=attempts, sha=last_sha
        )

    # ----- internals ------------------------------------------------------------------

    def _read(self, run_id: int) -> ReservedContext:
        try:
            return self._reader.read(run_id)
        except Exception:  # noqa: BLE001 - an unreadable context is "not verifiable", never "free"
            logger.warning("Reserved context reader raised for run %s.", run_id)
            return _context(verifiable=False)

    def _use_rules(
        self,
        run_id: int,
        rules_outcome: ValidationOutcome,
        reason: str,
        baseline: Sequence[NetworkSpec],
        *,
        attempts: int,
        sha: str | None,
    ) -> ResolvedNetworkPlan:
        """``useRules``: the deterministic plan, or ``NetworkPlanInvalid`` when it was rejected."""
        if rules_outcome.plan is None:
            self._audit.final(
                run_id,
                source="none",
                fallback_used=True,
                fallback_reason=reason,
                attempts=attempts,
                failures=rules_outcome.failures,
                baseline=baseline,
            )
            raise NetworkPlanInvalid(rules_outcome.failures)
        self._audit.final(
            run_id,
            source="rules",
            fallback_used=True,
            fallback_reason=reason,
            attempts=attempts,
            plan=rules_outcome.plan,
            baseline=baseline,
            proposal_sha256=sha,
        )
        return ResolvedNetworkPlan(rules_outcome.plan, "rules", reason, attempts, sha)
