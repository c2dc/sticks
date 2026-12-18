"""Target steps of the environment phase: ``plan_targets`` to ``create_targets`` and binding.

``CurationEnvironmentProvisioner.provision`` owns the order of the whole phase. This module
holds the Run-scoped state and the logic of the steps that create the dynamic targets, so the
provisioner file stays readable:

``plan_targets``, ``resolve_image``, ``inspect_image``, ``decide_preparation``,
``prepare_target``, ``plan_networks``, ``allocate_networks``, ``create_networks``,
``allocate_addresses``, ``create_targets`` and ``bind_addresses`` (the order of the design
table). Each step returns ``None`` on success or a :class:`StepFailure` with its
``failed_step``. Nothing here reads a ``NetworkPlanProposal``: the networks of the plan come
only from the ``ApprovedNetworkPlan`` that ``NetworkPlanResolver.resolve`` returns, and
``allocate_networks`` and ``create_networks`` loop over that plan's ``networks`` (any count).

Fail-closed rules kept here:

* The ``run_targets`` row is written before the container exists and moves forward only.
* A target counts as attached only after the ``SafetyGate`` approved a fresh snapshot of its
  planned ``(network, leased IP)`` set.
* A role token left after binding, or an address outside the Run lab set, fails the step.
"""

from __future__ import annotations

import dataclasses
import ipaddress
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models.domain import ImageCatalog, RunTarget, TargetNetworkLease
from app.services.ai.command_checks import find_foreign_addresses
from app.services.ai.phase_log import PhaseLogRecorder, redact
from app.services.ai.run_manifest import patch_manifest_targets
from app.services.containment.docker_engine_query import (
    DockerEngineQuery,
    DockerObjectNotFound,
    DockerUnavailable,
)
from app.services.environment.address_allocator import (
    AddressAllocator,
    NetworkLeaseNotFound,
    PoolExhausted,
)
from app.services.environment.address_binder import AddressBinder
from app.services.environment.build_cache import BUILD_HASH_LABEL, ImageNotFoundError
from app.services.environment.compose_executor import CommandResult, LogLine
from app.services.environment.egress import attack_attachments_for
from app.services.environment.image_inspector import (
    ImageFacts,
    ImageInspectionError,
    ImageInspector,
)
from app.services.environment.image_resolver import (
    SOURCE_IMAGE_CATALOG,
    SOURCE_IMAGE_CATALOG_SEMANTIC,
    ImageNeed,
    ImageResolution,
    ImageResolver,
    PortCoverage,
)
from app.services.environment.image_usage import ImageKind, ImageUsageStore
from app.services.environment.lab_labels import target_label_set
from app.services.environment.lab_topology import (
    FIXED_ATTACKERS,
    AddressLease,
    LeaseState,
    NetworkLease,
    target_container_name,
)
from app.services.environment.network_allocator import (
    NetworkAllocator,
    NetworkAlreadyLeased,
    SubnetPoolExhausted,
    TooManyNetworks,
    UnapprovedPlan,
)
from app.services.environment.network_plan_resolver import (
    NetworkPlanInvalid,
    NetworkPlanResolver,
    ProposalSignals,
)
from app.services.environment.network_plan_validator import ApprovedNetworkPlan, format_failure
from app.services.environment.on_demand_install import (
    ON_DEMAND_BASE_IMAGE,
    PACKAGE_NAME_KIND,
    PACKAGE_NAME_NEEDED_CAUSE,
    PATH_CATALOG_IMAGE,
    PATH_ON_DEMAND_INSTALL,
    PREPARATION_PROCEDURE_KIND,
    PREPARATION_PROCEDURE_NEEDED_CAUSE,
    DockerCliReleaseSource,
    PreparationProcedure,
    ReleaseSource,
    distribution_of,
    is_usable_procedure,
    is_valid_package_name,
    lookup_package_name,
    lookup_preparation_procedure,
    normalize_identity,
    package_name_ask,
    parse_preparation_procedure,
    preparation_procedure_ask,
    store_package_name,
    store_preparation_procedure,
)
from app.services.environment.preparation import (
    InstallationPlanError,
    PreparationDecider,
    PreparationDecision,
    PreparationPhase,
    build_installation_plan,
    find_software_finding,
)
from app.services.environment.safety_gate import SafetyGate
from app.services.environment.target_plan import (
    StepArgumentView,
    TargetPlan,
    TargetPlanner,
    TargetSpec,
    build_token_table,
)
from app.services.environment.target_preparer import (
    PreparationStepRecord,
    PreparedTarget,
    TargetPreparationError,
    TargetPreparer,
)
from app.services.environment.target_registry import (
    RunTargetRecord,
    RunTargetStore,
    RunTargetWriter,
    SafetyDecisionPoint,
)
from app.services.environment.target_runtime import (
    LabNetworkManager,
    TargetCreateSpec,
    TargetRuntime,
    Unreadable,
    create_target_networks,
)
from app.services.image_port_enrichment_service import (
    InspectionWriteResult,
    record_inspected_ports,
)

logger = logging.getLogger(__name__)

__all__ = [
    "PipelineDeps",
    "StepFailure",
    "TargetPipeline",
    "TargetProvisioningContext",
    "TargetView",
]

OnLog = Callable[[LogLine], None]

_CATALOG_SOURCES = (SOURCE_IMAGE_CATALOG, SOURCE_IMAGE_CATALOG_SEMANTIC)
SOURCE_ON_DEMAND_BASE = "on_demand_base"
#: ``path`` values of the ``preparation_procedure`` Phase_Log entry.
PROCEDURE_PATH_INTERNAL_CACHE = "internal_cache"
PROCEDURE_PATH_RESEARCHED = "researched"
PROCEDURE_PATH_SHORTFALL = "shortfall"
_ADDRESS_IN_USE = ("address already in use", "already in use")
_MAX_TAIL_LINES = 20


# --------------------------------------------------------------------------------------
# Public value types
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class TargetProvisioningContext:
    """Run-scoped input of ``provision``: what only the caller of the environment phase knows.

    ``plan_seed`` is the Plan_Seed made at the start of the Run (its role tokens are already
    in the Step_Arguments), ``step_arguments`` are the Run's commands with their role tokens
    still symbolic, and ``signals`` are the facts shown to the network plan agent.
    ``recorder`` receives the Phase_Log entries of the phase. ``network_resolver`` may be
    given when the caller built one around its own recorder and chat model.
    """

    run_id: int
    plan_seed: TargetPlan
    step_arguments: Sequence[StepArgumentView] = ()
    signals: ProposalSignals = field(default_factory=ProposalSignals)
    recorder: PhaseLogRecorder | None = None
    network_resolver: NetworkPlanResolver | None = None
    # `artifacts["intel"]` of the Run (an IntelFinding dump); `None` when there is none.
    intel: dict[str, Any] | None = None
    # `artifacts["package_name_answer"]` written by the intel phase on resume; `None` if none.
    package_name_answer: dict[str, Any] | None = None
    # True when the run may still hop to intel for a package name (budget left, no refusal).
    may_ask_package_name: bool = False
    # `ask` texts the router already handled for this phase (loop guard).
    asked_package_names: frozenset[str] = frozenset()
    # `artifacts["preparation_procedure_answer"]` written by the intel phase on resume.
    preparation_procedure_answer: dict[str, Any] | None = None
    # True when the run may still hop to intel for a preparation procedure.
    may_ask_preparation_procedure: bool = False
    # Output channel: the pipeline appends the `information_need` it wants answered, and the
    # environment node declares it after the step failed with `package_name_needed`.
    information_needs: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class StepFailure:
    """A failed step: the ``failed_step``, a readable message and an optional cause code."""

    step: str
    message: str
    cause: str | None = None


class TargetView(BaseModel):
    """One registered target as the environment phase output shows it."""

    role_key: str
    container_name: str
    status: str
    image_ref: str | None = None
    image_digest: str | None = None
    image_source: str | None = None
    build_hash: str | None = None
    # (real network name, leased IP), primary network first. One entry per planned network.
    attachments: list[tuple[str, str]] = Field(default_factory=list)


@dataclass(frozen=True)
class PipelineDeps:
    """Collaborators of the target steps. The provisioner builds them (lazily, or injected)."""

    session_factory: Callable[[], Session]
    planner: TargetPlanner
    image_resolver_factory: Callable[[Session], ImageResolver]
    image_inspector_factory: Callable[[Session], ImageInspector]
    decider: PreparationDecider
    preparer: TargetPreparer
    runtime: TargetRuntime
    network_manager: LabNetworkManager
    network_allocator: NetworkAllocator
    address_allocator: AddressAllocator
    engine: DockerEngineQuery
    gate: SafetyGate
    targets_store: RunTargetStore
    targets_writer: RunTargetWriter
    image_usage: ImageUsageStore
    network_resolver_factory: Callable[[PhaseLogRecorder | None], NetworkPlanResolver]
    # Lists installable versions for the on-demand install; `None` uses the docker CLI.
    release_source: ReleaseSource | None = None


@dataclass
class _TargetWork:
    """Image work of one target spec across resolve, inspect, decide and prepare."""

    spec: TargetSpec
    candidates: list[ImageResolution] = field(default_factory=list)
    index: int = -1  # position of the pulled candidate in ``candidates``
    resolution: ImageResolution | None = None  # the pulled candidate, digest filled
    facts: ImageFacts | None = None
    decision: PreparationDecision | None = None
    prepared: PreparedTarget | None = None
    attempts: list[tuple[str, str]] = field(default_factory=list)  # (image, reason) dropped
    image_path: str = PATH_CATALOG_IMAGE  # catalog image or on-demand install
    image_path_reason: str = ""

    def run_image(self) -> str:
        """The image reference the container is created from (prepared tag or pinned base)."""
        if self.prepared is not None:
            return self.prepared.image_ref
        assert self.resolution is not None and self.resolution.digest is not None  # noqa: S101 -- resolved before the image is used
        return self.resolution.digest


def _format_attempts(attempts: list[tuple[str, str]]) -> str:
    """Readable summary of every dropped candidate: `after N attempts: <image>: <reason>; ...`."""
    detail = "; ".join(f"{image}: {reason}" for image, reason in attempts)
    noun = "attempt" if len(attempts) == 1 else "attempts"
    return f"after {len(attempts)} {noun}: {detail}"


def _text(result: CommandResult) -> str:
    return "\n".join(line.text for line in result.lines if line.stream != "comando").lower()


def _last_error(result: CommandResult) -> str:
    stderr = [line.text for line in result.lines if line.stream in ("stderr", "stdout")]
    return stderr[-1] if stderr else f"exit code {result.code}"


def _to_network_lease(row: TargetNetworkLease) -> NetworkLease:
    return NetworkLease(
        id=row.id,
        run_id=row.run_id,
        network_key=row.network_key,
        network_name=row.network_name,
        subnet=ipaddress.IPv4Network(row.subnet),
        gateway=row.gateway,
        state=LeaseState(row.state),
        plan_source=row.plan_source,
        hint_cidr=ipaddress.IPv4Network(row.hint_cidr) if row.hint_cidr else None,
        hint_honored=row.hint_honored,
    )


# --------------------------------------------------------------------------------------
# The pipeline
# --------------------------------------------------------------------------------------


class TargetPipeline:
    """Run-scoped state and steps. One instance per ``provision`` call."""

    def __init__(
        self,
        deps: PipelineDeps,
        context: TargetProvisioningContext,
        campaign_id: str,
        *,
        on_log: OnLog,
    ) -> None:
        self._deps = deps
        self._ctx = context
        self._on_log = on_log
        self.run_id = context.run_id
        self.campaign_id = campaign_id
        self.seed: TargetPlan = context.plan_seed
        self.plan: TargetPlan = context.plan_seed
        self.approved: ApprovedNetworkPlan | None = None
        self.network_leases: list[NetworkLease] = []
        self.address_leases: list[AddressLease] = []
        self.bound_commands: dict[str, str] = {}
        self._work: dict[str, _TargetWork] = {}

    # ------------------------------------------------------------------ helpers

    def _log(self, step: str, text: str, stream: str = "info") -> None:
        self._on_log(LogLine(step=step, stream=stream, text=text))

    def _entry(self, entry_type: str, **fields: Any) -> None:
        """One Phase_Log entry. Best effort: a failed write never changes the outcome."""
        recorder = self._ctx.recorder
        if recorder is None:
            return
        try:
            recorder.record(entry_type, **redact(fields))
        except Exception:
            logger.exception("could not record the %s entry", entry_type)

    def _advance(self, role_key: str, status: str, **fields: object) -> None:
        self._deps.targets_writer.advance(self.run_id, role_key, status, **fields)

    def _fail(self, role_key: str) -> None:
        self._deps.targets_writer.advance(self.run_id, role_key, "failed")

    def work_of(self, role_key: str) -> _TargetWork | None:
        return self._work.get(role_key)

    def expected_targets(self) -> list[RunTargetRecord]:
        """The registered targets, read from ``run_targets`` now."""
        return self._deps.targets_store.expected_targets(self.run_id)

    def attachments_of(self, record: RunTargetRecord) -> list[tuple[str, str]]:
        """``(real network, leased IP)`` of the target's own planned networks, primary first.

        Raises ``ValueError`` when a lease is missing (the caller fails closed).
        """
        return attack_attachments_for(record, self.plan, self.network_leases, self.address_leases)

    def role_for_host_label(self, label: str) -> str | None:
        """The one planned role a host label names (the only role when the plan has one)."""
        specs = self.plan.specs
        if len(specs) == 1:
            return specs[0].role_key
        words = set("".join(c if c.isalnum() else " " for c in label.lower()).split())
        matches = [s.role_key for s in specs if s.role_key in words]
        return matches[0] if len(matches) == 1 else None

    def _patch_manifest(self) -> None:
        """Write ``agent_runs.manifest.targets`` (best effort, Req. 16.2)."""
        try:
            with self._deps.session_factory() as session:
                targets = list(
                    session.scalars(
                        select(RunTarget).where(
                            RunTarget.run_id == self.run_id, RunTarget.status != "removed"
                        )
                    ).all()
                )
                networks = list(
                    session.scalars(
                        select(TargetNetworkLease).where(
                            TargetNetworkLease.run_id == self.run_id,
                            TargetNetworkLease.state == LeaseState.ACTIVE.value,
                        )
                    ).all()
                )
                members = {n.network_key: list(n.member_roles) for n in self.plan.networks}
                patch_manifest_targets(
                    self.run_id, self.plan.plan_hash, targets, networks, members=members
                )
        except Exception:
            logger.exception("could not write the manifest targets of run %s", self.run_id)

    # ------------------------------------------------------------------ plan_targets

    def plan_targets(self, params: Any) -> StepFailure | None:
        """Refine the seed, record the plan and register the ``planned`` rows (Req. 1.5, 2.7)."""
        step = "plan_targets"
        try:
            final = self._deps.planner.refine(self.seed, params, list(self._ctx.step_arguments))
        except ValueError as exc:
            return StepFailure(step, f"could not refine the target plan: {exc}")
        self.plan = final
        self._entry(
            "target_plan",
            stage="final",
            plan_hash=final.plan_hash,
            specs=[s.role_key for s in final.specs],
            target_specs=[
                {
                    "role_key": s.role_key,
                    "kind": s.kind.value,
                    "services": list(s.services),
                    "ports": list(s.ports),
                    "technique_ids": list(s.technique_ids),
                    "signals": [
                        {
                            "source": sig.source.value,
                            "technique_id": sig.technique_id,
                            "value": sig.value,
                            "served": sig.served,
                        }
                        for sig in s.signals
                    ],
                }
                for s in final.specs
            ],
            networks_stage="baseline",
            networks=[
                {
                    "network_key": n.network_key,
                    "members": list(n.member_roles),
                    "attacker_reachable": n.attacker_reachable,
                    "depth": n.depth,
                    "rationale": n.rationale,
                }
                for n in final.networks
            ],
            network_notes=list(final.network_notes),
            dropped_roles=list(final.dropped_roles),
            unserved_signals=[
                {"value": s.value, "technique_id": s.technique_id} for s in final.unserved_signals
            ],
        )
        if not final.specs:
            unserved = ", ".join(
                f"{s.value} ({s.technique_id})" if s.technique_id else s.value
                for s in final.unserved_signals
            )
            return StepFailure(
                step,
                "the target plan has no target after refinement; unserved signals: "
                + (unserved or "none recorded"),
            )
        for spec in final.specs:
            self._deps.targets_writer.register(
                self.run_id,
                self.campaign_id,
                spec.role_key,
                target_container_name(self.run_id, spec.role_key),
                spec.model_dump(mode="json"),
                list(spec.step_ids),
            )
            self._work[spec.role_key] = _TargetWork(spec=spec)
        self._log(step, f"target plan: {', '.join(s.role_key for s in final.specs)}")
        self._patch_manifest()
        return None

    # ------------------------------------------------------------------ images

    @staticmethod
    def _need_of(spec: TargetSpec) -> ImageNeed:
        return ImageNeed(
            target_os=spec.target_os,
            services=tuple(spec.services),
            ports=tuple(spec.ports),
            packages=tuple(r.name for r in spec.requirements if r.kind == "package"),
            kind_hint=spec.kind.value,
            role_key=spec.role_key,
            software_identity=tuple(spec.software_identity),
            software_version=spec.software_version,
        )

    def _present_locally(self, ref: str) -> bool:
        try:
            label = self._deps.runtime.read_image_label(ref, BUILD_HASH_LABEL)
        except (ImageNotFoundError, ValueError):
            return False
        return not isinstance(label, Unreadable)

    def _pull(self, candidate: ImageResolution) -> tuple[ImageResolution | None, str]:
        """Pull through the host Docker Engine and pin the digest. ``(None, reason)`` on failure."""
        try:
            pulled = self._deps.runtime.pull_image(candidate.image, on_log=self._on_log)
        except ValueError as exc:
            return None, str(exc)
        if pulled.code == 0:
            digest = pulled.digest or candidate.image
            return dataclasses.replace(candidate, digest=digest), ""
        if self._present_locally(candidate.image):
            # Offline or rate limited, but the image is already on this host.
            return dataclasses.replace(candidate, digest=candidate.image), ""
        return None, _last_error(CommandResult(code=pulled.code, lines=pulled.lines))

    def _materialize(self, work: _TargetWork) -> str | None:
        """Pull the next candidate that can be pulled. ``None`` on success, else the reason."""
        reason = "no candidate"
        while work.index + 1 < len(work.candidates):
            work.index += 1
            candidate = work.candidates[work.index]
            resolution, reason = self._pull(candidate)
            if resolution is None:
                self._log(
                    "resolve_image",
                    f"{work.spec.role_key}: could not pull {candidate.image}: {reason}",
                    "stderr",
                )
                self._record_skipped(work, candidate.image, "pull", reason)
                continue
            work.resolution = resolution
            work.facts = None
            work.decision = None
            self._entry(
                "image_resolution",
                role_key=work.spec.role_key,
                image=resolution.image,
                source=resolution.source,
                digest=resolution.digest,
                rank=resolution.rank,
                port_coverage=resolution.port_coverage,
                ports_source=resolution.ports_source,
            )
            self._advance(
                work.spec.role_key,
                "image_resolved",
                image_ref=resolution.image,
                image_digest=resolution.digest,
                image_source=resolution.source,
            )
            return None
        return reason

    def resolve_image(self) -> StepFailure | None:
        step = "resolve_image"
        limit = get_settings().preparation_max_candidates
        for work in self._work.values():
            role = work.spec.role_key
            try:
                with self._deps.session_factory() as session:
                    resolver = self._deps.image_resolver_factory(session)
                    work.candidates = resolver.resolve_candidates(self._need_of(work.spec), limit)
            except Exception as exc:  # noqa: BLE001 -- a catalog or lookup failure fails the step
                self._fail(role)
                return StepFailure(step, f"image resolution failed for role {role}: {exc}")
            if not work.candidates:
                failure = self._install_on_demand(work)
                if failure is not None:
                    self._fail(role)
                    return failure
                continue
            work.image_path_reason = f"the resolver found {len(work.candidates)} candidate image(s)"
            reason = self._materialize(work)
            if reason is not None:
                self._fail(role)
                detail = f" {_format_attempts(work.attempts)}" if work.attempts else f": {reason}"
                return StepFailure(
                    step, f"no candidate image could be pulled for role {role}{detail}"
                )
            self._record_image_path(work)
        return None

    def _record_image_path(self, work: _TargetWork) -> None:
        """Audit which path produced the image of the target and why."""
        self._entry(
            "image_path",
            role_key=work.spec.role_key,
            path=work.image_path,
            reason=work.image_path_reason,
            image=work.resolution.image if work.resolution else None,
        )

    def _intel_software_for(self, spec: TargetSpec) -> dict[str, Any] | None:
        """The intel software entry of the first identity of `spec` that has one."""
        for identity in spec.software_identity:
            found = find_software_finding(self._ctx.intel, identity)
            if found is not None:
                return found
        return None

    def _resolve_package_name(
        self, software: dict[str, Any], identity: str, distribution: str
    ) -> tuple[str | None, StepFailure | None]:
        """Package name of `identity` on `distribution`: stored name, else intel research.

        Order (Req. 7.1 to 7.5): the ``package_name_mapping`` cache first; on a miss the
        intel answer of the resume (cached back); with no answer yet, an
        ``information_need`` is queued and the step stops with ``package_name_needed``.
        """
        step = "resolve_image"
        exact = software.get("exact_version")
        version = exact.strip() if isinstance(exact, str) and exact.strip() else None
        key = normalize_identity(identity)
        try:
            with self._deps.session_factory() as session:
                cached = lookup_package_name(session, key, distribution, version)
        except Exception as exc:  # noqa: BLE001 -- a lookup failure fails the step closed
            return None, StepFailure(step, f"package name lookup failed for {identity}: {exc}")
        if cached:
            self._entry(
                "package_name",
                software=identity,
                distribution=distribution,
                package_name=cached,
                origin="cache",
            )
            return cached, None

        answer = self._ctx.package_name_answer
        if (
            isinstance(answer, dict)
            and normalize_identity(str(answer.get("software_identity") or "")) == key
            and answer.get("distribution") == distribution
            and answer.get("version") == version
        ):
            name = answer.get("package_name")
            if name is None or not is_valid_package_name(name):
                detail = answer.get("reason") or "neither internal data nor research found it"
                return None, StepFailure(
                    step,
                    f"no package name of {identity} on {distribution}: {detail}",
                )
            sources = [str(s) for s in answer.get("sources") or [] if s]
            self._cache_package_name(key, distribution, version, name, sources)
            self._entry(
                "package_name",
                software=identity,
                distribution=distribution,
                package_name=name,
                origin="research",
                sources=sources,
            )
            return name, None

        ask = package_name_ask(identity, distribution)
        if not self._ctx.may_ask_package_name or ask in self._ctx.asked_package_names:
            return None, StepFailure(
                step,
                f"no package name of {identity} on {distribution}: it is not stored "
                "and research could not be requested",
            )
        self._ctx.information_needs.append(
            {
                "from_phase": "intel",
                "asked_by": "environment",
                "resume_to": "environment",
                "kind": PACKAGE_NAME_KIND,
                "ask": ask,
                "payload": {
                    "software_identity": key,
                    "distribution": distribution,
                    "version": version,
                },
            }
        )
        return None, StepFailure(
            step,
            f"package name of {identity} on {distribution} requested from intel",
            cause=PACKAGE_NAME_NEEDED_CAUSE,
        )

    def _obtain_procedure(
        self,
        work: _TargetWork,
        software: dict[str, Any],
        identity: str,
        distribution: str | None,
        package_name: str | None,
    ) -> tuple[PreparationProcedure | None, StepFailure | None]:
        """Procedure for a service whose intel entry has none.

        Order (Req. 8.3 to 8.5): the ``preparation_procedure_mapping`` cache first (path
        ``internal_cache``); on a miss the intel answer of the resume, cached back (path
        ``researched``); with no answer yet, ask intel. Every outcome is recorded with its
        ``path`` (``internal_cache``, ``researched`` or ``shortfall``).

        Never loops: with no budget, after a refusal or when the same ask was handled, the
        install proceeds without a procedure and the shortfall is recorded (Req. 8.5).
        """
        step = "resolve_image"
        role = work.spec.role_key
        exact = software.get("exact_version")
        version = exact.strip() if isinstance(exact, str) and exact.strip() else None
        key = normalize_identity(identity)

        # Internal first (Req. 8.3): a stored procedure is reused with no research hop.
        if distribution:
            cached: PreparationProcedure | None = None
            try:
                with self._deps.session_factory() as session:
                    cached = lookup_preparation_procedure(session, key, distribution, version)
            except Exception:
                logger.exception("preparation procedure lookup failed for %s", key)
            if is_usable_procedure(cached):
                self._entry(
                    "preparation_procedure",
                    role_key=role,
                    software=identity,
                    distribution=distribution,
                    path=PROCEDURE_PATH_INTERNAL_CACHE,
                    origin="cache",
                    procedure=cached.model_dump(mode="json") if cached else None,
                )
                return cached, None

        answer = getattr(self._ctx, "preparation_procedure_answer", None)
        if (
            isinstance(answer, dict)
            and normalize_identity(str(answer.get("software_identity") or "")) == key
            and answer.get("distribution") == distribution
            and answer.get("version") == version
        ):
            sources = [str(s) for s in answer.get("sources") or [] if s]
            try:
                obtained = parse_preparation_procedure(answer.get("procedure"))
            except ValueError as exc:
                obtained = None
                answer = {**answer, "reason": f"the researched procedure is invalid: {exc}"}
            if obtained is not None and is_usable_procedure(obtained) and distribution:
                self._cache_procedure(key, distribution, version, obtained, sources)
                self._entry(
                    "preparation_procedure",
                    role_key=role,
                    software=identity,
                    distribution=distribution,
                    path=PROCEDURE_PATH_RESEARCHED,
                    origin="research",
                    sources=sources,
                    procedure=obtained.model_dump(mode="json"),
                )
                return obtained, None
            self._entry(
                "preparation_procedure",
                role_key=role,
                software=identity,
                distribution=distribution,
                path=PROCEDURE_PATH_SHORTFALL,
                origin="research",
                shortfall=str(answer.get("reason") or "research returned no usable procedure"),
                sources=sources,
            )
            return None, None

        ask = preparation_procedure_ask(identity, distribution or "unknown")
        if (
            not getattr(self._ctx, "may_ask_preparation_procedure", False)
            or ask in self._ctx.asked_package_names
            or not distribution
        ):
            self._entry(
                "preparation_procedure",
                role_key=role,
                software=identity,
                distribution=distribution,
                path=PROCEDURE_PATH_SHORTFALL,
                origin="none",
                shortfall="no procedure is known and research could not be requested",
            )
            return None, None
        ports = list(work.spec.ports)
        payload: dict[str, Any] = {
            "software_identity": key,
            "distribution": distribution,
            "version": version,
            "package_name": package_name,
            "question": ask,
        }
        if ports:
            payload["expected_port"] = ports[0]
        self._ctx.information_needs.append(
            {
                "from_phase": "intel",
                "asked_by": "environment",
                "resume_to": "environment",
                "kind": PREPARATION_PROCEDURE_KIND,
                "ask": ask,
                "payload": payload,
            }
        )
        return None, StepFailure(
            step,
            f"preparation procedure of {identity} on {distribution} requested from intel",
            cause=PREPARATION_PROCEDURE_NEEDED_CAUSE,
        )

    def _cache_procedure(
        self,
        key: str,
        distribution: str,
        version: str | None,
        procedure: PreparationProcedure,
        sources: list[str],
    ) -> None:
        """Persist a researched procedure. Best effort: a failed write never fails the install."""
        source = ", ".join(sources)[:500] if sources else "research"
        try:
            with self._deps.session_factory() as session:
                store_preparation_procedure(session, key, distribution, version, procedure, source)
                session.commit()
        except Exception:
            logger.exception("could not cache the procedure of %s on %s", key, distribution)

    def _cache_package_name(
        self, key: str, distribution: str, version: str | None, name: str, sources: list[str]
    ) -> None:
        """Persist a researched name. Best effort: a failed write never fails the install."""
        source = ", ".join(sources)[:500] if sources else "research"
        try:
            with self._deps.session_factory() as session:
                store_package_name(session, key, distribution, version, name, source)
                session.commit()
        except Exception:
            logger.exception("could not cache the package name of %s on %s", key, distribution)

    def _install_on_demand(self, work: _TargetWork) -> StepFailure | None:
        """Fallback when the resolver found no image: install the intel software on a base image.

        Runs only after `resolve_candidates` returned nothing. Without an intel finding for
        the target no install is invented and the step fails as before. A release that cannot
        be listed or chosen fails the target closed with the plan error (Req. 5.3).
        """
        step = "resolve_image"
        role = work.spec.role_key
        software = self._intel_software_for(work.spec)
        if software is None:
            return StepFailure(step, f"no image available for role {role}")
        identity = str(software.get("identity") or "")
        work.image_path = PATH_ON_DEMAND_INSTALL
        work.image_path_reason = (
            f"the resolver found no image for {identity}; installing it on {ON_DEMAND_BASE_IMAGE}"
        )
        work.candidates = [
            ImageResolution(
                image=ON_DEMAND_BASE_IMAGE,
                source=SOURCE_ON_DEMAND_BASE,
                target_os=work.spec.target_os,
            )
        ]
        reason = self._materialize(work)
        if reason is None:
            reason = self._inspect(work)
        if reason is not None or work.resolution is None or work.facts is None:
            return StepFailure(
                step, f"on-demand base image for role {role} is not usable: {reason}"
            )
        manager = work.facts.package_manager
        distribution = distribution_of(manager)
        package_name: str | None = None
        if distribution is not None:
            package_name, failure = self._resolve_package_name(software, identity, distribution)
            if failure is not None:
                return failure
        source = self._deps.release_source or DockerCliReleaseSource()
        try:
            procedure = parse_preparation_procedure(software.get("preparation_procedure"))
            if not is_usable_procedure(procedure):
                procedure, failure = self._obtain_procedure(
                    work, software, identity, distribution, package_name
                )
                if failure is not None:
                    return failure
            extra_steps = procedure.steps(package_name or "service") if procedure else []
        except ValueError as exc:
            return StepFailure(
                step, f"on-demand preparation of {identity} for role {role} is invalid: {exc}"
            )
        try:
            releases = (
                source.list_releases(work.resolution.image, manager, package_name)
                if manager and package_name
                else []
            )
            plan, version = build_installation_plan(
                role_key=role,
                base_image_digest=work.resolution.digest or work.resolution.image,
                package_manager=manager,
                software=software,
                releases=releases,
                package_name=package_name,
                extra_packages=procedure.packages if procedure else (),
                extra_steps=extra_steps,
            )
        except InstallationPlanError as exc:
            return StepFailure(step, f"on-demand install failed for role {role}: {exc}")
        work.decision = PreparationDecision(
            outcome="needs_preparation",
            evidence=[],
            plan=plan,
            reasons=[work.image_path_reason, f"pinned {identity} {version}"],
        )
        self._record_image_path(work)
        return None

    @staticmethod
    def _write_back_ports(
        session: Session, resolution: ImageResolution, facts: ImageFacts
    ) -> tuple[InspectionWriteResult | None, list[int] | None]:
        """Cache the inspected ports on the catalog row, in the caller's transaction.

        Best effort: an exception is logged and swallowed, and a savepoint keeps a failed
        write from poisoning the session that commits the inspection.
        Returns ``(result, catalog_ports_before_write)``; ``(None, None)`` on failure.
        """
        try:
            with session.begin_nested():
                row_ports = session.scalar(
                    select(ImageCatalog.ports).where(
                        ImageCatalog.image == resolution.image,
                        ImageCatalog.target_os == resolution.target_os,
                    )
                )
                result = record_inspected_ports(
                    session, resolution.image, resolution.target_os, facts.exposed_ports
                )
            return result, sorted(row_ports) if row_ports is not None else None
        except Exception:
            logger.exception("could not write the inspected ports of %s back", resolution.image)
            return None, None

    def _record_port_mismatch(
        self,
        work: _TargetWork,
        resolution: ImageResolution,
        facts: ImageFacts,
        write_result: InspectionWriteResult | None,
        catalog_ports: list[int] | None,
    ) -> None:
        """Audit a gap between the catalog ports and the inspected ports (Req. 9.5, 10.2)."""
        curated_mismatch = (
            write_result is not None
            and write_result.status == "curated_kept"
            and write_result.mismatch
        )
        missed_claim = resolution.port_coverage == PortCoverage.COVERS.value and bool(
            set(work.spec.ports) - set(facts.exposed_ports)
        )
        if not (curated_mismatch or missed_claim):
            return
        self._entry(
            "catalog_port_mismatch",
            role_key=work.spec.role_key,
            image=resolution.image,
            catalog_ports=catalog_ports,
            inspected_ports=sorted(set(facts.exposed_ports)),
            ports_source=resolution.ports_source,
        )

    def _inspect(self, work: _TargetWork) -> str | None:
        """Inspect the pulled candidate. ``None`` on success, else the reason."""
        assert work.resolution is not None and work.resolution.digest is not None  # noqa: S101 -- set by _materialize
        seen_cache = False

        def on_log(line: LogLine) -> None:
            nonlocal seen_cache
            if "reused from cache" in line.text:
                seen_cache = True
            self._on_log(line)

        resolution = work.resolution
        write_result: InspectionWriteResult | None = None
        catalog_ports: list[int] | None = None
        try:
            with self._deps.session_factory() as session:
                inspector = self._deps.image_inspector_factory(session)
                facts = inspector.inspect(resolution.digest, on_log=on_log)
                if resolution.source in _CATALOG_SOURCES:
                    write_result, catalog_ports = self._write_back_ports(session, resolution, facts)
                session.commit()
        except ImageInspectionError as exc:
            return str(exc)
        work.facts = facts
        self._record_port_mismatch(work, resolution, facts, write_result, catalog_ports)
        self._entry(
            "image_facts",
            role_key=work.spec.role_key,
            digest=facts.digest,
            cache="hit" if seen_cache else "miss",
            package_manager=facts.package_manager,
            os_family=facts.os_family,
            exposed_ports=list(facts.exposed_ports),
        )
        return None

    def inspect_image(self) -> StepFailure | None:
        step = "inspect_image"
        for work in self._work.values():
            reason = self._inspect(work)
            if reason is not None:
                self._fail(work.spec.role_key)
                return StepFailure(step, f"image of role {work.spec.role_key}: {reason}")
        return None

    def _record_decision(self, work: _TargetWork, decision: PreparationDecision) -> None:
        resolution = work.resolution
        self._entry(
            "preparation_decision",
            role_key=work.spec.role_key,
            outcome=decision.outcome,
            image=resolution.image if resolution else None,
            rank=resolution.rank if resolution else None,
            evidence=[
                {
                    "requirement": f"{e.requirement.kind}:{e.requirement.name}",
                    "satisfied": e.satisfied,
                    "evidence": e.evidence,
                }
                for e in decision.evidence
            ],
            reasons=list(decision.reasons),
            plan_hash=decision.plan.plan_hash if decision.plan else None,
        )

    def _next_usable_candidate(self, work: _TargetWork) -> bool:
        """Pull and inspect the next candidate that can be both. ``False`` when none is left."""
        while self._materialize(work) is None:
            reason = self._inspect(work)
            if reason is None:
                return True
            assert work.resolution is not None  # noqa: S101 -- set by _materialize
            self._record_skipped(work, work.resolution.image, "inspect", reason)
        return False

    def _record_skipped(self, work: _TargetWork, image: str, stage: str, reason: str) -> None:
        """Audit a candidate that was dropped (never retried) before the next one is tried."""
        work.attempts.append((image, reason))
        self._entry(
            "candidate_skipped",
            role_key=work.spec.role_key,
            image=image,
            stage=stage,
            reason=reason,
        )

    def decide_preparation(self) -> StepFailure | None:
        """Decide per target, trying the next image candidate on ``cannot_satisfy`` (Req. 5.6)."""
        step = "decide_preparation"
        for work in self._work.values():
            role = work.spec.role_key
            if work.image_path == PATH_ON_DEMAND_INSTALL:
                continue  # the install plan was built from the intel finding
            while True:
                assert work.facts is not None  # noqa: S101 -- inspect_image ran
                decision = self._deps.decider.decide(work.spec, work.facts)
                self._record_decision(work, decision)
                if decision.outcome != "cannot_satisfy":
                    work.decision = decision
                    break
                unsatisfied = [
                    f"{e.requirement.kind}:{e.requirement.name}"
                    for e in decision.evidence
                    if not e.satisfied
                ]
                last_reason = "; ".join([*decision.reasons, *unsatisfied])
                if work.resolution is not None:
                    work.attempts.append((work.resolution.image, last_reason))
                if not self._next_usable_candidate(work):
                    self._fail(role)
                    return StepFailure(
                        step,
                        f"no image candidate satisfies role {role} "
                        f"{_format_attempts(work.attempts)}",
                    )
        return None

    def prepare_target(self) -> StepFailure | None:
        """Bake the Prepared_Image of each ``needs_preparation`` target (Req. 7.5, 7.10)."""
        step = "prepare_target"
        for work in self._work.values():
            role = work.spec.role_key
            decision = work.decision
            assert decision is not None  # noqa: S101 -- decide_preparation ran
            if decision.outcome == "needs_preparation" and decision.plan is not None:

                def on_record(record: PreparationStepRecord) -> None:
                    entry = record.as_phase_log_entry()
                    entry.pop("type", None)
                    self._entry("preparation_step", **entry)

                try:
                    work.prepared = self._deps.preparer.prepare(
                        decision.plan, on_log=self._on_log, on_record=on_record
                    )
                except TargetPreparationError as exc:
                    self._fail(role)
                    tail = " | ".join(exc.tail[-_MAX_TAIL_LINES:])
                    return StepFailure(step, f"{exc}: {tail}" if tail else str(exc))
            else:
                self._log(step, f"{role}: image is ready as is; preparation skipped")
            prepared = work.prepared
            self._advance(
                role,
                "prepared",
                prepared_image_ref=prepared.image_ref if prepared and prepared.build_hash else None,
                build_hash=prepared.build_hash if prepared else None,
                preparation={
                    "outcome": decision.outcome,
                    "evidence": [e.model_dump(mode="json") for e in decision.evidence],
                    "plan": decision.plan.model_dump(mode="json") if decision.plan else None,
                    **(
                        {"image_path": work.image_path, "image_path_reason": work.image_path_reason}
                        if work.image_path == PATH_ON_DEMAND_INSTALL
                        else {}
                    ),
                    "records": [r.model_dump(mode="json") for r in prepared.records]
                    if prepared
                    else [],
                },
            )
        return None

    def run_runtime_steps(
        self,
        record: RunTargetRecord,
        phase: PreparationPhase,
        executor: Any,
    ) -> StepFailure | None:
        """Run the attached ``runtime_online`` or ``runtime_offline`` steps of one target."""
        work = self._work.get(record.role_key)
        if work is None or work.prepared is None or not work.prepared.steps_for(phase):
            return None

        def on_record(step_record: PreparationStepRecord) -> None:
            entry = step_record.as_phase_log_entry()
            entry.pop("type", None)
            self._entry("preparation_step", **entry)

        try:
            self._deps.preparer.run_runtime_steps(
                work.prepared,
                record.container_name,
                phase,
                executor,
                on_log=self._on_log,
                on_record=on_record,
            )
        except TargetPreparationError as exc:
            tail = " | ".join(exc.tail[-_MAX_TAIL_LINES:])
            return StepFailure("prepare_target", f"{exc}: {tail}" if tail else str(exc))
        return None

    # ------------------------------------------------------------------ networks

    def _issued_tokens(self) -> dict[str, tuple[str, str]]:
        """Seed tokens that a Step_Argument already uses (they must keep resolving, rule V9)."""
        used = {token for step in self.plan.step_targets for token in step.tokens}
        return {t: target for t, target in build_token_table(self.seed).items() if t in used}

    def plan_networks(self) -> StepFailure | None:
        """Resolve the network plan. Only an ``ApprovedNetworkPlan`` is ever stored."""
        step = "plan_networks"
        resolver = self._ctx.network_resolver or self._deps.network_resolver_factory(
            self._ctx.recorder
        )
        try:
            resolved = resolver.resolve(
                self.run_id,
                self.plan,
                self.seed.networks,
                self._issued_tokens(),
                self._ctx.signals,
            )
        except NetworkPlanInvalid as exc:
            detail = "; ".join(format_failure(f) for f in exc.failures) or str(exc)
            return StepFailure(
                step,
                f"even the deterministic network plan was rejected by the validator: {detail}",
                cause="network_plan_invalid",
            )
        except Exception as exc:  # noqa: BLE001 -- no plan can be approved, so nothing reaches Docker
            return StepFailure(
                step,
                f"the network plan could not be resolved: {type(exc).__name__}: {exc}",
                cause="network_plan_error",
            )
        try:
            self.plan = self.plan.with_approved_networks(resolved.plan)
        except (TypeError, ValueError) as exc:
            return StepFailure(step, f"the approved network plan was not accepted: {exc}")
        self.approved = resolved.plan
        self._log(
            step,
            f"network plan approved (source {resolved.plan.source}): "
            + ", ".join(n.network_key for n in resolved.plan.networks),
        )
        return None

    def allocate_networks(self) -> StepFailure | None:
        """Lease one subnet per approved network, all or nothing (Req. 22.2, 22.3, 22.9)."""
        step = "allocate_networks"
        if self.approved is None:
            return StepFailure(step, "no approved network plan to allocate")
        try:
            leases = self._deps.network_allocator.lease(self.run_id, self.approved)
        except (
            UnapprovedPlan,
            TooManyNetworks,
            SubnetPoolExhausted,
            NetworkAlreadyLeased,
            DockerUnavailable,
            LookupError,
        ) as exc:
            return StepFailure(step, f"could not lease the target network subnets: {exc}")
        self.network_leases = list(leases)
        self._log_leases(leases)
        return None

    def _log_leases(self, leases: Sequence[NetworkLease], *, relocated: bool = False) -> None:
        by_key = {n.network_key: n for n in (self.approved.networks if self.approved else ())}
        for lease in leases:
            net = by_key.get(lease.network_key)
            self._entry(
                "network_lease",
                network_key=lease.network_key,
                network=lease.network_name,
                subnet=str(lease.subnet),
                attacker_reachable=net.attacker_reachable if net else None,
                plan_source=lease.plan_source,
                hint_cidr=str(lease.hint_cidr) if lease.hint_cidr else None,
                hint_honored=lease.hint_honored,
                relocated=relocated,
            )

    def _active_network_leases(self) -> list[NetworkLease]:
        with self._deps.session_factory() as session:
            rows = session.scalars(
                select(TargetNetworkLease).where(
                    TargetNetworkLease.run_id == self.run_id,
                    TargetNetworkLease.state == LeaseState.ACTIVE.value,
                )
            ).all()
            return [_to_network_lease(row) for row in rows]

    def _release_absent_network_leases(self) -> None:
        """Release the lease of every network confirmed absent. Keep the others (fail-closed)."""
        try:
            leases = self._active_network_leases()
        except Exception:
            logger.exception("could not read the network leases of run %s", self.run_id)
            return
        for lease in leases:
            try:
                self._deps.engine.inspect_network(lease.network_name)
            except DockerObjectNotFound:
                self._deps.network_allocator.release(lease)
            except DockerUnavailable:
                logger.warning("network %s not confirmed absent; lease kept", lease.network_name)

    def create_networks(self) -> StepFailure | None:
        """Create every approved network (internal, leased subnet), with rollback."""
        step = "create_networks"
        if self.approved is None:
            return StepFailure(step, "no approved network plan to create")
        result = create_target_networks(
            self._deps.network_manager,
            self._deps.network_allocator,
            run_id=self.run_id,
            campaign_id=self.campaign_id,
            plan=self.approved,
            leases=self.network_leases,
            on_log=self._on_log,
        )
        if not result.ok:
            self._release_absent_network_leases()
            return StepFailure(step, result.failure or "could not create the target networks")
        moved = [
            lease
            for lease in result.leases
            if all(lease.id != old.id for old in self.network_leases)
        ]
        self.network_leases = list(result.leases)
        if moved:
            self._log_leases(moved, relocated=True)
        self._patch_manifest()
        return None

    # ------------------------------------------------------------------ addresses

    def allocate_addresses(self) -> StepFailure | None:
        """One address per target and per network the target belongs to (Req. 9.1)."""
        step = "allocate_addresses"
        lease_by_key = {lease.network_key: lease for lease in self.network_leases}
        for spec in self.plan.specs:
            nets = self.plan.networks_of(spec.role_key)
            if not nets:
                return StepFailure(step, f"role {spec.role_key} is a member of no network")
            for net in nets:
                lease = lease_by_key.get(net.network_key)
                if lease is None:
                    return StepFailure(step, f"network {net.network_key} has no active lease")
                try:
                    granted = self._deps.address_allocator.lease(
                        self.run_id,
                        spec.role_key,
                        net.network_key,
                        lease.subnet,
                        docker_query=self._deps.engine,
                    )
                except PoolExhausted as exc:
                    return StepFailure(
                        step, f"{exc} (network {net.network_key}: {lease.network_name})"
                    )
                except (NetworkLeaseNotFound, DockerUnavailable) as exc:
                    return StepFailure(
                        step,
                        f"could not lease an address on {net.network_key} ({lease.network_name}): "
                        f"{exc}",
                    )
                self.address_leases.append(granted)
                self._entry(
                    "address_lease",
                    role_key=spec.role_key,
                    network_key=net.network_key,
                    ip=granted.ip,
                )
        return None

    # ------------------------------------------------------------------ containers

    def _create_spec(
        self, work: _TargetWork, attachments: list[tuple[str, str]]
    ) -> TargetCreateSpec:
        settings = get_settings()
        prepared = work.prepared
        resolution = work.resolution
        assert resolution is not None  # noqa: S101 -- set by resolve_image
        first_network, first_ip = attachments[0]
        return TargetCreateSpec(
            name=target_container_name(self.run_id, work.spec.role_key),
            image=work.run_image(),
            labels=target_label_set(
                self.run_id,
                self.campaign_id,
                work.spec.role_key,
                image_ref=resolution.image,
                build_hash=prepared.build_hash if prepared else None,
            ),
            first_network=first_network,
            first_ip=first_ip,
            extra_networks=tuple(attachments[1:]),
            hostname=work.spec.role_key,
            env={},
            named_volumes={},
            memory_limit=settings.target_memory_limit,
            pids_limit=settings.target_pids_limit,
        )

    def _conflicting_lease(
        self, record: RunTargetRecord, result: CommandResult
    ) -> AddressLease | None:
        """The lease of the failing ``--ip`` when Docker reported an address in use."""
        text = _text(result)
        if not any(marker in text for marker in _ADDRESS_IN_USE):
            return None
        failing = next(
            (line.text for line in reversed(result.lines) if line.stream == "comando"), ""
        )
        tokens = set(failing.split())
        for lease in self.address_leases:
            if lease.role_key == record.role_key and lease.ip in tokens:
                return lease
        return None

    def _requarantine(self, lease: AddressLease, why: str) -> AddressLease | None:
        """Quarantine ``lease`` and lease the next free address on the same network."""
        net_lease = next(
            (n for n in self.network_leases if n.network_key == lease.network_key), None
        )
        if net_lease is None:
            return None
        self._deps.address_allocator.quarantine(lease, why)
        self.address_leases = [a for a in self.address_leases if a.id != lease.id]
        try:
            granted = self._deps.address_allocator.lease(
                self.run_id,
                lease.role_key,
                lease.network_key,
                net_lease.subnet,
                docker_query=self._deps.engine,
            )
        except (PoolExhausted, NetworkLeaseNotFound, DockerUnavailable) as exc:
            logger.warning("no replacement address for %s: %s", lease.role_key, exc)
            return None
        self.address_leases.append(granted)
        self._entry(
            "address_lease",
            role_key=granted.role_key,
            network_key=granted.network_key,
            ip=granted.ip,
            replaces=lease.ip,
        )
        return granted

    def _touch_usage(self, work: _TargetWork) -> None:
        """Record the image use when a target starts (best effort, Req. 15.1)."""
        try:
            ref = work.run_image()
            image_id = self._deps.runtime.image_id(ref)
            if image_id is None:
                return
            kind: ImageKind = "prepared" if work.prepared and work.prepared.build_hash else "pulled"
            self._deps.image_usage.touch(ref, image_id, kind, self.run_id)
        except Exception:
            logger.exception("could not record the image usage of %s", work.spec.role_key)

    def _remove_created(self, names: Sequence[str]) -> None:
        for name in reversed(names):
            result = self._deps.runtime.remove_target(name, on_log=self._on_log)
            if result.code != 0:
                logger.warning("rollback could not remove target %s of run %s", name, self.run_id)

    def create_targets(self) -> StepFailure | None:
        """Create, label and start every target on its own planned networks (Req. 3.6, 8.1)."""
        step = "create_targets"
        limit = get_settings().max_allocation_attempts
        records = {r.role_key: r for r in self.expected_targets()}
        created: list[str] = []
        for spec in self.plan.specs:
            role = spec.role_key
            record = records.get(role)
            work = self._work.get(role)
            if record is None or work is None:
                self._remove_created(created)
                return StepFailure(step, f"role {role} is not registered in run_targets")
            name = target_container_name(self.run_id, role)
            attempt = 0
            while True:
                try:
                    attachments = self.attachments_of(record)
                except ValueError as exc:
                    self._fail(role)
                    self._remove_created(created)
                    return StepFailure(step, str(exc))
                result = self._deps.runtime.create_target(
                    self._create_spec(work, attachments), on_log=self._on_log
                )
                if result.code == 0:
                    break
                self._deps.runtime.remove_target(name, on_log=self._on_log)
                conflict = self._conflicting_lease(record, result)
                attempt += 1
                if conflict is None or attempt >= limit:
                    self._fail(role)
                    self._remove_created(created)
                    return StepFailure(step, f"could not create {name}: {_last_error(result)}")
                if self._requarantine(conflict, f"address in use while creating {name}") is None:
                    self._fail(role)
                    self._remove_created(created)
                    return StepFailure(step, f"no replacement address for {name}")
            created.append(name)
            try:
                live = self._deps.engine.inspect_container(name)
            except (DockerUnavailable, DockerObjectNotFound) as exc:
                self._fail(role)
                self._remove_created(created)
                return StepFailure(step, f"cannot verify the created target {name}: {exc}")
            self._advance(role, "created", container_id=live.container_id)
            self._touch_usage(work)

            # A network change: the gate must approve the attached set before we go on.
            snap = self._deps.gate.snapshot(self.run_id, SafetyDecisionPoint.REISOLATE)
            verdict = self._deps.gate.check_reisolated(snap, record, attachments)
            if not verdict.approved:
                self._fail(role)
                self._remove_created(created)
                return StepFailure(
                    step,
                    f"safety gate did not approve the networks of {name}: "
                    + "; ".join(verdict.reasons),
                )
            self._advance(role, "attached")
        self._patch_manifest()
        return None

    # ------------------------------------------------------------------ binding

    def lab_addresses(self) -> set[str]:
        """The Run lab set: attacker addresses plus every leased address of the Run."""
        addresses = {host.plane_ip for host in FIXED_ATTACKERS}
        for lease in self.network_leases:
            for host in FIXED_ATTACKERS:
                if host.target_side_host is not None:
                    addresses.add(str(lease.subnet.network_address + host.target_side_host))
        addresses.update(a.ip for a in self.address_leases if a.state == LeaseState.ACTIVE)
        return addresses

    def bind_addresses(self) -> StepFailure | None:
        """Render role tokens into leased addresses (Req. 4.3, 4.4, 4.5, 4.6)."""
        step = "bind_addresses"
        try:
            table = build_token_table(self.plan)
        except ValueError as exc:
            return StepFailure(step, f"role tokens are ambiguous: {exc}")
        ip_by_pair = {
            (a.role_key, a.network_key): a.ip
            for a in self.address_leases
            if a.state == LeaseState.ACTIVE
        }
        bindings = {token: ip_by_pair[pair] for token, pair in table.items() if pair in ip_by_pair}
        lab = self.lab_addresses()
        bound: dict[str, str] = {}
        for argument in self._ctx.step_arguments:
            step_id = str(argument.id)
            before = argument.command or ""
            result = AddressBinder.bind(before, bindings)
            if not result.complete:
                return StepFailure(
                    step,
                    f"step {step_id} still has unbound role tokens: {', '.join(result.unresolved)}",
                )
            foreign = find_foreign_addresses(result.command, lab)
            if foreign:
                return StepFailure(
                    step,
                    f"step {step_id} names addresses outside the Run lab set: {', '.join(foreign)}",
                )
            if result.replaced:
                self._entry("binding", step_id=step_id, before=before, after=result.command)
            bound[step_id] = result.command
        self.bound_commands = bound
        return None

    # ------------------------------------------------------------------ outputs

    def target_views(self) -> list[TargetView]:
        """The registered targets with their image facts and planned attachments."""
        views: list[TargetView] = []
        for record in self.expected_targets():
            work = self._work.get(record.role_key)
            try:
                attachments = self.attachments_of(record)
            except ValueError:
                attachments = []
            resolution = work.resolution if work else None
            views.append(
                TargetView(
                    role_key=record.role_key,
                    container_name=record.container_name,
                    status=record.status,
                    image_ref=resolution.image if resolution else None,
                    image_digest=resolution.digest if resolution else None,
                    image_source=resolution.source if resolution else None,
                    build_hash=work.prepared.build_hash if work and work.prepared else None,
                    attachments=attachments,
                )
            )
        return views

    def mark_isolated(self) -> None:
        """Move every registered target to ``isolated_verified`` (after an approved pre-flight)."""
        for record in self.expected_targets():
            self._advance(record.role_key, "isolated_verified")
        self._patch_manifest()

    def mark_failed(self) -> None:
        """Mark every registered target ``failed`` (forward-only: ``failed`` is final here)."""
        for record in self.expected_targets():
            if record.status != "isolated_verified":
                self._fail(record.role_key)
