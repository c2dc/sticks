"""Environment-creation seam: ``EnvironmentProvisioner`` + DTOs + curation.

This module defines the **per-origin extension point** of the environment phase (Simulation-
environment creation) in the agentic pipeline, and also carries the historical
provisioning seam for compatibility. It separates *how* a Campaign's
environment is created/verified (today by curation over the static
``docker-compose`` lab, tomorrow by an AI agent that **creates**
containers/VMs/networks dynamically) from the *rest* of the system, so a
``ai_generated`` implementation can be plugged in later **without** changing this
signature (Req. 9.1, 16.3, 16.4).

Typed the environment phase output (task 7.1):

``IsolationSummary`` / ``ContainerVerdict``
    Serializable (Pydantic) projection of the ``containment`` package's
    :class:`IsolationResult` — per-container verdict + overall result (Req. 9.8,
    14.3).

``ProvisionedEnvironment``
    The environment phase output: a ready and isolated environment (campaign, platform,
    target containers, ``compose``, isolation summary, loaded Abilities, origin)
    — Req. 9.8.

``EnvironmentProvisioner``
    A ``@runtime_checkable`` :class:`typing.Protocol` with a single operation —
    ``prepare(campaign) -> ProvisioningResult`` — that prepares/verifies a
    Campaign's environment and returns a typed result carrying: whether the
    environment is **ready/isolated**, the per-container isolation verdicts and
    the **topology** (hosts/networks/mermaid) for display. The curation
    implementation only **verifies and exposes** (read-only); the future
    ``AiEnvironmentProvisioner`` will **create** the environment under the same
    signature.

``ProvisioningResult``
    The typed result of a preparation/verification: ``ready``/``isolated``, the
    :class:`~app.services.containment.IsolationResult` with the per-container
    verdicts and the
    :class:`~app.services.environment.topology_builder.TopologyResponse` with the
    contained-environment topology.

``CurationEnvironmentProvisioner``
    The curation implementation of this iteration. It does **NOT** start, create
    or modify containers (read-only); **no AI and no public network**. In
    ``provision`` it (1) resolves the target containers from the
    ``EnvironmentParameters``, (2) **loads the ordered Abilities** (by the attack flow's
    ``atomic_ordering``) and the Adversary into Caldera reusing
    ``CalderaClient.load_abilities``/``load_adversary`` — the client is
    **injectable** (a *fake* in the tests, the real one in production) — and (3)
    **verifies the isolation** via
    :func:`app.services.containment.inspect_isolation` with an **injectable**
    :class:`~app.services.containment.ContainerInspector` (a fake inspector in the
    tests, the real Docker adapter in production), BEFORE completing (fail-closed:
    an empty list **or** an unavailable daemon fails). It verifies exactly the
    containers the Execution will attack.

As in the rest of the service packages (``flow``), the seam is a
``@runtime_checkable Protocol`` and the external dependencies (inspector,
Campaign) are **injected**, with the production defaults resolved lazily.

_Requirements: 5.1, 5.4, 5.5, 5.7, 10.2_
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models.enums import TranslationSource
from app.services.ai.phase_log import PhaseLogRecorder
from app.services.containment import (
    ContainerInspector,
    IsolationResult,
)
from app.services.containment.docker_engine_query import (
    DockerEngineQuery,
    DockerSdkEngineQuery,
    DockerUnavailable,
)
from app.services.curated_case_models import CaseData
from app.services.curated_case_reader import (
    build_case_from_db,
    is_curated,
    list_curated_names,
)
from app.services.environment.address_allocator import AddressAllocator
from app.services.environment.compose_executor import (
    CommandResult,
    ComposeExecutor,
    DockerComposeExecutor,
    LogLine,
)
from app.services.environment.egress import (
    DockerEgressProber,
    DockerEgressWindow,
    EgressProber,
    EgressVerdict,
    EgressWindow,
    attack_networks_of,
    egress_lost,
    egress_network_for,
)
from app.services.environment.health import (
    ContainerStateInspector,
    HealthSummary,
    inspect_health,
)
from app.services.environment.image_inspector import DockerImageInspector, ImageInspector
from app.services.environment.image_resolver import ImageResolver
from app.services.environment.image_usage import ImageUsageStore
from app.services.environment.lab_teardown import LabTeardown, read_live_lab_config
from app.services.environment.lab_topology import (
    FIXED_ATTACKERS,
    LabConfigDrift,
    LiveLabConfig,
    diff_lab_config,
)
from app.services.environment.network_allocator import NetworkAllocator
from app.services.environment.network_plan_proposer import NetworkPlanProposer
from app.services.environment.network_plan_resolver import (
    DefaultReservedContextReader,
    NetworkPlanAudit,
    NetworkPlanResolver,
)
from app.services.environment.network_plan_validator import NetworkPlanValidator
from app.services.environment.operationalization import (
    EnvironmentParameters,
    EnvironmentPlatform,
)
from app.services.environment.preparation import PreparationDecider, PreparationPhase
from app.services.environment.safety_gate import SafetyGate
from app.services.environment.target_pipeline import (
    PipelineDeps,
    StepFailure,
    TargetPipeline,
    TargetProvisioningContext,
    TargetView,
)
from app.services.environment.target_plan import (
    RuleNetworkPlanner,
    RuleTargetPlanner,
    TargetPlanner,
)
from app.services.environment.target_preparer import TargetPreparer
from app.services.environment.target_registry import (
    RunTargetStore,
    RunTargetWriter,
    SafetyDecisionPoint,
)
from app.services.environment.target_runtime import (
    DockerCliLabNetworkManager,
    DockerCliTargetRuntime,
    LabNetworkManager,
    TargetRuntime,
)
from app.services.environment.target_setup import (
    DockerTargetSetup,
    SetupPhase,
    TargetSetup,
    classify_commands,
)
from app.services.environment.topology_builder import TopologyResponse, compose_path
from app.services.environment.topology_service import TopologyService
from app.services.environment.vm_confirmation_gate import VmConfirmationRecord

# ---------------------------------------------------------------------------
# Typed the environment phase output DTOs (task 7.1)
# ---------------------------------------------------------------------------


class ContainerVerdict(BaseModel):
    """Isolation verdict of **one** target container (Req. 9.8, 14.3, 14.4).

    Serializable (Pydantic) mirror of
    :class:`~app.services.containment.ContainerIsolationVerdict` (an internal
    ``dataclass`` of the ``containment`` package), to compose the typed the environment phase
    output and the API JSON contracts without leaking the internal dataclass.

    Attributes:
        container: Name/id of the inspected container.
        isolated: ``True`` iff the container passed **all** the isolation checks
            (attached exclusively to ``internal: true`` networks, with no external
            bridge and no external DNS — Req. 14.2).
        reasons: Readable reasons why the container is **not** isolated; empty
            when ``isolated`` is ``True`` (Req. 14.4).
        external_networks: Names of the attached networks judged non-internal.
        external_dns: DNS servers judged external.
    """

    container: str
    isolated: bool
    reasons: list[str] = Field(default_factory=list)
    external_networks: list[str] = Field(default_factory=list)
    external_dns: list[str] = Field(default_factory=list)


class IsolationSummary(BaseModel):
    """Typed isolation summary — per-container + overall verdict (Req. 9.8, 14.3).

    Serializable (Pydantic) projection of
    :class:`~app.services.containment.IsolationResult` for the environment phase output and
    the API JSON contracts. Carries the **overall** result (``approved``) and the
    **per-container** verdict (``verdicts``), so the environment phase screen shows the
    reason for each non-isolated container (Req. 9.7, 14.4).

    Attributes:
        approved: ``True`` iff **all** target containers are isolated (overall
            pass/fail result — Req. 14.3). Fail-closed: an empty list of
            containers fails.
        verdicts: Per-container verdict, in the order they were checked.
    """

    approved: bool = False
    verdicts: list[ContainerVerdict] = Field(default_factory=list)

    @classmethod
    def from_isolation_result(cls, result: IsolationResult) -> IsolationSummary:
        """Convert the ``containment`` :class:`IsolationResult` into this summary.

        The environment phase seam reuses the ``containment`` package (single source of the
        read-only isolation check, Req. 14.1) and **projects** its ``dataclass``
        into this Pydantic model — without duplicating the internal/external
        classification logic.
        """
        return cls(
            approved=result.passed,
            verdicts=[
                ContainerVerdict(
                    container=v.container,
                    isolated=v.isolated,
                    reasons=list(v.reasons),
                    external_networks=list(v.external_networks),
                    external_dns=list(v.external_dns),
                )
                for v in result.verdicts
            ],
        )

    @property
    def non_isolated(self) -> list[ContainerVerdict]:
        """The verdicts of the containers that failed the isolation."""
        return [v for v in self.verdicts if not v.isolated]


class EgressVerdictView(BaseModel):
    """Serializable projection of one host's egress verdict (Req. 5.4, 8.1).

    Pydantic mirror of the ``egress`` package's ``EgressVerdict`` *dataclass*
    (defined later, under tasks 4/7), carried in the environment phase output and the API
    JSON contracts without leaking the internal dataclass. It records, per target
    container, whether egress was **positively verified as lost** and whether that
    read-only probe was **conclusive** — the signal the ``verificar_egresso`` step
    consumes before applying any offline setup (fail-closed: a non-conclusive
    probe is treated as egress-present — Req. 5.5).

    Attributes:
        container: Name/id of the probed target container.
        egress_lost: ``True`` iff the read-only external probe **failed** — i.e.
            the host could not reach the public endpoint, so egress is lost
            (approves). ``False`` when egress is still present (reproves).
        conclusive: ``True`` iff the probe produced a definite result; a
            non-conclusive probe is treated as egress-present (fail-closed).
        reason: Readable reason/outcome of the probe, for the screen and the
            console line consistency (Req. 8.2); empty when not applicable.
    """

    container: str
    egress_lost: bool = False
    conclusive: bool = False
    reason: str = ""


class SubphaseSummary(BaseModel):
    """Outcome of the environment-phase subphases build_online (Build online) / runtime_isolated (Runtime) — Req. 6.3.

    Serializable summary of the two subphases inserted into the provisioning
    pipeline. It is attached to the :class:`ProvisionedEnvironment` (``subphases``)
    so the screen's prerequisites checklist can show "online prerequisites
    obtained", "egress lost (verified)" and keep "isolation approved", and so the
    :attr:`ProvisionedEnvironment.ready` property can require the new gates in
    addition to the inherited ones (Req. 6.3, 6.4).

    All fields default to ``False``/empty, so an output built before the
    subphases run (e.g. an early failure) carries a not-approved summary — the
    screen always receives the full shape, and ``ready`` stays ``False``.

    Attributes:
        build_online_ok: ``True`` iff subphase **build_online** (Build online) completed
            for **all** hosts — the online prerequisites were obtained inside the
            controlled egress window and the window was closed again.
        egress_closed: ``True`` iff the egress window was closed for **all** hosts
            — no target is left with egress open (containment invariant, Req. 8.3).
        egress_lost_verified: ``True`` iff the loss of egress was **positively
            verified** (conclusive probe failing to reach the outside) for all
            hosts **before** any offline setup (Req. 5.4). Fail-closed.
        offline_applied: ``True`` iff subphase **runtime_isolated** (Runtime isolated) applied
            the offline setup for all hosts.
        egress_verdicts: Per-host :class:`EgressVerdictView`, in the order the
            hosts were probed — the detail backing ``egress_lost_verified``.
    """

    build_online_ok: bool = False
    egress_closed: bool = False
    egress_lost_verified: bool = False
    offline_applied: bool = False
    egress_verdicts: list[EgressVerdictView] = Field(default_factory=list)


class ProvisionedEnvironment(BaseModel):
    """The environment phase output — a ready and isolated environment (Req. 9.8).

    Typed artifact produced by :meth:`EnvironmentProvisioner.provision` when the
    campaign environment is ready: the target containers resolved from the
    :class:`~app.services.environment.operationalization.EnvironmentParameters`,
    the curated lab's ``compose`` file, the isolation summary (per-container +
    overall verdict) and the indicator that the ordered Abilities were loaded into
    Caldera (Req. 9.5, 9.8).

    The environment phase only completes when the three prerequisites pass —
    ``health.approved`` is ``True`` (healthy containers — Req. 5.1),
    ``loaded_abilities`` is ``True`` (Abilities in Caldera — Req. 5.2) and
    ``isolation.approved`` is ``True`` (isolation approved — Req. 5.3) —, which the
    :attr:`ready` property summarizes (Req. 5.5); otherwise the execution phase is blocked
    (Req. 6.4) and ``failed_step``/``error_message`` identify **what** and **why**
    the step failed (Req. 7.1, 7.2).

    Attributes:
        campaign_id: *Slug* of the Campaign whose environment was provisioned.
        platform: Environment platform — ``CONTAINER`` in this spec (Req. 9.3,
            17.1); VM admitted with no redesign (Req. 17.2).
        target_containers: Target containers resolved from the
            ``EnvironmentParameters`` (the same ones the execution phase's execution will
            attack).
        compose_file: Path of the curated lab's ``docker/docker-compose.yml``
            (Req. 9.4); ``None`` when not applicable.
        isolation: :class:`IsolationSummary` with the per-container verdict and
            the overall result (Req. 9.8, 14.3). Empty (not approved) when the
            pipeline fails before the ``verificar_isolamento`` step.
        health: :class:`~app.services.environment.health.HealthSummary` with the
            per-container health verdict and the overall result of the
            ``aguardar_saude`` step (Req. 5.1). Empty (not approved) when the
            pipeline fails before that step (e.g. bringing the containers up
            failed).
        loaded_abilities: ``True`` iff the ordered Abilities were loaded into
            Caldera in the attack flow order (Req. 5.2, 9.5).
        origin: Provisioning origin — ``curadoria_humana`` today; extensible to
            ``ai_generated`` without changing the model (Req. 16.3, 16.4).
        run_id: The Run the targets belong to (teardown and the safety gate need it).
        targets: The registered targets (:class:`TargetView`), each with its status,
            image facts and ``(network, leased IP)`` attachments. :attr:`ready` requires at
            least one and every one ``isolated_verified``.
        target_plan_hash: Hash of the final Target_Plan (it covers the specs and the
            Network_Specs, never subnets or addresses).
        bound_commands: The Step_Arguments after address binding, by step id.
        failure_cause: Stable cause code of the failure, when the design names one.
        subphases: :class:`SubphaseSummary` with the outcome of the environment-phase
            subphases build_online (Build online) / runtime_isolated (Runtime isolated) — the online
            prerequisites, the egress window closure, the positively-verified
            egress loss, the offline setup and the per-host egress verdicts
            (Req. 6.3). Defaults to a not-approved summary, so an output built
            before the subphases run keeps the full shape with ``ready`` ``False``.
        vm_confirmation: :class:`~app.services.environment.vm_confirmation_gate.VmConfirmationRecord`
            recording the VM_Confirmation_Gate verdict (Req. 14.6-14.8). The
            application **always** provisions a container (Container_Preference,
            Req. 14.6): the effective platform is always ``CONTAINER`` and the VM
            count provisioned is always ``0``. When a campaign would require a VM,
            this record carries the explicit-confirmation request to the Researcher
            (Req. 14.7) and marks the VM as a future contract **not** executed
            (Req. 14.8). Defaults to a dormant record (not triggered) on the normal
            container-only path.
        failed_step: The pipeline step that failed — one of the inherited
            ``"subir_conteineres"``, ``"aguardar_saude"``,
            ``"carregar_abilities"``, ``"verificar_isolamento"`` or one of the new
            subphase steps ``"build_online"``, ``"encerrar_egresso"``,
            ``"reisolar"``, ``"verificar_egresso"``, ``"setup_offline"`` — or
            ``None`` when the pipeline completed (Req. 7.1, 8.1). The screen uses
            this field to highlight the offending step.
        error_message: Readable cause of the step failure, consistent with the
            terminal's last error line (Req. 7.2, 7.5); ``None`` on success.
    """

    campaign_id: str
    platform: EnvironmentPlatform = EnvironmentPlatform.CONTAINER
    target_containers: list[str] = Field(default_factory=list)
    run_id: int | None = None
    targets: list[TargetView] = Field(default_factory=list)
    target_plan_hash: str | None = None
    # Step_Argument id -> command with every role token rendered into a leased address.
    bound_commands: dict[str, str] = Field(default_factory=dict)
    compose_file: str | None = None
    isolation: IsolationSummary = Field(default_factory=IsolationSummary)
    health: HealthSummary = Field(default_factory=HealthSummary)
    loaded_abilities: bool = False
    subphases: SubphaseSummary = Field(default_factory=SubphaseSummary)
    vm_confirmation: VmConfirmationRecord = Field(default_factory=VmConfirmationRecord)
    origin: TranslationSource = TranslationSource.HUMAN_CURATION
    failed_step: str | None = None
    error_message: str | None = None
    # Stable cause code of the failure when the design names one (``lab_config_drift``,
    # ``network_plan_invalid``, ...); ``None`` otherwise.
    failure_cause: str | None = None

    @property
    def ready(self) -> bool:
        """``True`` iff all prerequisites passed and no step failed.

        The environment approval (Req. 5.5) requires **all** the execution
        prerequisites. The **inherited** gates: healthy containers
        (``health.approved``), Abilities loaded into Caldera (``loaded_abilities``)
        and isolation approved (``isolation.approved``). Plus the **new** environment-phase
        subphase gates (Req. 6.3): the online prerequisites obtained
        (``subphases.build_online_ok``), the loss of egress positively verified
        (``subphases.egress_lost_verified``) and the offline setup applied
        (``subphases.offline_applied``). ``failed_step is None`` confirms the
        pipeline walked all the steps without an early return. While ``ready`` is
        ``False``, the execution phase remains blocked (Req. 6.4).
        """
        return (
            self.failed_step is None
            and bool(self.targets)
            and all(t.status == "isolated_verified" for t in self.targets)
            and self.health.approved
            and self.loaded_abilities
            and self.isolation.approved
            and self.subphases.build_online_ok
            and self.subphases.egress_lost_verified
            and self.subphases.offline_applied
        )


class DeprovisioningResult(BaseModel):
    """Typed result of the environment teardown at the end of the execution phase (Req. 12).

    The deprovisioning is **always** invoked at the end of the execution phase, on technique
    success or failure (Req. 10.8, 12.1). Instead of raising an exception for the
    expected failure path, :meth:`EnvironmentProvisioner.deprovision` returns this
    typed result, so the completion seam (task 8.4) decides — the execution phase
    completion only happens when the environment was actually deprovisioned (Req.
    10.9). When the teardown fails, the **remaining resources** are identified for
    the Researcher (Req. 12.3).

    Attributes:
        deprovisioned: ``True`` iff the campaign environment was removed
            successfully (the created containers were removed — Req. 12.2).
        remaining_resources: When ``deprovisioned`` is ``False``, the resources
            (containers/networks) that **remained** provisioned, for the report to
            identify to the Researcher (Req. 12.3). Empty on success.
        origin: The :class:`~app.models.enums.TranslationSource` of the
            provisioner that performed the teardown — keeps the origin coherent
            (Req. 12, 16.3).
        message: Readable text of the result (success or the cause of the failure).
    """

    deprovisioned: bool = False
    remaining_resources: list[str] = Field(default_factory=list)
    origin: TranslationSource = TranslationSource.HUMAN_CURATION
    message: str = ""


@dataclass(frozen=True)
class ProvisioningResult:
    """Typed result of preparing/verifying a Campaign's environment (environment phase).

    Carries everything the environment phase auto-completion (task 4.2) and the Provisioning
    screen need to decide and display:

    Attributes:
        campaign_id: *Slug* of the Campaign whose environment was prepared/verified.
        ready: ``True`` iff the environment is **ready for Execution** — that is,
            verified as isolated. For curation, ``ready == isolated`` (it creates
            nothing; it can only declare ready an already-isolated environment).
            For a future AI that creates the environment, ``ready`` may also
            encompass the actual provisioning, keeping the same signature.
        isolated: ``True`` iff **all** target containers are isolated
            (``isolation.passed``). It is the containment signal of Req. 5 — if
            ``False``, the environment phase does not complete and the execution phase is blocked.
        isolation: The :class:`~app.services.containment.IsolationResult` with the
            per-container verdicts (failure reasons for display/error).
        topology: The
            :class:`~app.services.environment.topology_builder.TopologyResponse` of
            the contained environment (hosts, internal networks, Mermaid), for the
            environment phase screen — displayed even when ``isolated`` is ``False`` (the
            reason accompanies the verdicts).
    """

    campaign_id: str
    ready: bool
    isolated: bool
    isolation: IsolationResult
    topology: TopologyResponse


@dataclass(frozen=True)
class _SubphaseOutcome:
    """Internal result of the build_online/runtime_isolated orchestration (task 7).

    Carries what :meth:`CurationEnvironmentProvisioner._run_subphases` resolved so
    the ``provision`` body can either return early with the offending
    ``failed_step`` + cause, or continue to the final isolation gate with the
    satisfied :class:`SubphaseSummary` and ``loaded_abilities`` outcome.

    Attributes:
        summary: The :class:`SubphaseSummary` built so far (partial on failure,
            satisfied on success — minus the final isolation gate which the caller
            still runs).
        loaded_abilities: ``True`` iff the ordered Abilities + Adversary were
            loaded into Caldera inside runtime_isolated (``carregar_abilities``).
        failed_step: The subphase step that failed (``build_online``/
            ``encerrar_egresso``/``reisolar``/``verificar_egresso``/
            ``setup_offline``/``carregar_abilities``), or ``None`` on success.
        error_message: Readable cause of the failure, or ``None`` on success.
    """

    summary: SubphaseSummary
    loaded_abilities: bool = False
    failed_step: str | None = None
    error_message: str | None = None

    @classmethod
    def failure(
        cls, failed_step: str, error_message: str, *, summary: SubphaseSummary
    ) -> _SubphaseOutcome:
        """Build a failed outcome, carrying the partial summary and the cause."""
        return cls(
            summary=summary,
            loaded_abilities=False,
            failed_step=failed_step,
            error_message=error_message,
        )


@runtime_checkable
class CalderaLoader(Protocol):
    """Minimal Caldera surface used by the environment phase — load Abilities/Adversary.

    Structural projection (``@runtime_checkable``) of the load operations of the
    :class:`~app.services.caldera.CalderaClient` that the environment phase reuses (Req. 9.5):
    pushing the curated Abilities and the Adversary to Caldera **before**
    completing. It is a ``Protocol`` so the tests inject a *fake* (no network, no
    daemon) and production injects the real client — the curation provisioner does
    not couple to the HTTP transport.

    Any object that exposes ``load_abilities``/``load_adversary`` with these
    signatures satisfies the protocol (structural duck typing), exactly as the
    :class:`~app.services.caldera.CalderaClient` already does.
    """

    def load_abilities(self, abilities: list[Mapping[str, Any]]) -> Any:
        """Load the list of curated Abilities into Caldera (``POST /api/v2/abilities``)."""
        ...

    def load_adversary(self, adversary: Mapping[str, Any]) -> Any:
        """Load the curated Adversary into Caldera (``POST /api/v2/adversaries``)."""
        ...


@runtime_checkable
class EnvironmentProvisioner(Protocol):
    """Per-**origin** the environment phase (Environment creation) seam — Req. 9.1, 16.3.

    A ``@runtime_checkable Protocol`` that defines the **extension point** of the
    environment creation, following the precedent of the other per-origin seams
    (``FlowGenerator`` in the flow phase, ``OperationalizerByOrigin`` in the operationalization phase): each
    origin (``curadoria_humana`` today, ``ai_generated`` in the future) is an
    implementation interchangeable by injection, **without** redesign (Req. 16.3,
    16.4).

    Any object that exposes these operations satisfies the protocol — no explicit
    inheritance is required (structural duck typing):

    - ``origin()`` — the :class:`~app.models.enums.TranslationSource` this
      implementation stamps on the output (``ProvisionedEnvironment.origin``).
    - ``provision(params)`` — creates/prepares the environment from the
      :class:`~app.services.environment.operationalization.EnvironmentParameters`
      (operationalization phase output), loads the ordered Abilities into Caldera and verifies the
      isolation, returning the ready and isolated :class:`ProvisionedEnvironment`
      (Req. 9.5, 9.6, 9.8).
    - ``deprovision(...)`` — removes the provisioned environment at the end of
      the execution phase (teardown), keeping the origin coherent (Req. 12).

    Today there is the curation implementation
    (:class:`CurationEnvironmentProvisioner`), which uses the curated
    ``docker/docker-compose.yml`` lab and only **verifies** the isolation
    (read-only, no network/AI). An AI implementation
    (``AiEnvironmentProvisioner``) that actually **creates** bespoke
    containers/VMs/networks fits later under the same signature (Req. 16.3).

    .. note::
        ``prepare(campaign)`` is kept for compatibility with the existing environment-phase
        the topology endpoints;
        the new ``origin``/``provision``/``deprovision`` methods implement the
        the environment phase seam of the agentic pipeline.
    """

    def origin(self) -> TranslationSource:
        """The :class:`~app.models.enums.TranslationSource` of this implementation.

        Stamped in ``ProvisionedEnvironment.origin`` — ``HUMAN_CURATION`` in
        curation; ``ai_generated`` in a future AI implementation (Req. 16.3).
        """
        ...

    def provision(
        self,
        params: EnvironmentParameters,
        *,
        on_log: Callable[[LogLine], None] = lambda _l: None,
        context: TargetProvisioningContext | None = None,
    ) -> ProvisionedEnvironment:
        """Create/prepare the environment from ``params`` and return the output.

        ``context`` carries the Run-scoped input of the dynamic target steps (run id, the
        Plan_Seed, the Step_Arguments). Without it the call fails closed at ``plan_targets``.

        It runs the provisioning as an **ordered and observable pipeline** of
        steps — ``subir_conteineres`` → ``aguardar_saude`` → ``carregar_abilities``
        → ``verificar_isolamento`` — each one emitting :class:`LogLine` through
        ``on_log`` (Req. 2). The curation implementation **brings up** the curated
        lab before loading the Abilities (Req. 9.5) and **verifying the isolation**
        read-only (Req. 5.3); the future AI creates the bespoke environment under
        the same signature (Req. 10.2).

        ``on_log`` is **keyword-only** with a *no-op* default, so the existing
        callers (``provision(params)``) stay valid unchanged; the environment phase service
        passes a callback that forwards the lines to the buffer and the screen
        terminal (Req. 2.2).

        Args:
            params: The operationalization phase output
                (:class:`~app.services.environment.operationalization.EnvironmentParameters`)
                — target containers and platform of the environment to provision.
            on_log: Callback invoked for each :class:`LogLine` emitted by the
                steps, in the order they come out; *no-op* default for
                compatibility.

        Returns:
            The :class:`ProvisionedEnvironment` — ready (``ready is True``) when the
            four steps pass, or with ``failed_step``/``error_message`` when one
            fails, keeping the environment phase incomplete (Req. 7.1).
        """
        ...

    def deprovision(
        self,
        environment: ProvisionedEnvironment,
        *,
        on_log: Callable[[LogLine], None] = lambda _l: None,
    ) -> DeprovisioningResult:
        """Remove the provisioned environment (teardown at the end of the execution phase — Req. 8).

        Always invoked after measuring and generating the report, on technique
        success or failure (Req. 8.1). Driven by the **same** per-origin seam,
        keeping the origin coherent with the provisioning (Req. 8.3). It returns a
        typed :class:`DeprovisioningResult`: on success ``deprovisioned=True``; on
        failure ``deprovisioned=False`` with the ``remaining_resources`` identified
        for the Researcher (Req. 8.4). The curation implementation **tears down**
        the curated lab via :meth:`ComposeExecutor.down` (``docker compose down`` —
        Req. 8.2); a future AI implementation removes the bespoke resources it
        created here, under the same signature.

        ``on_log`` is **keyword-only** with a *no-op* default, so the existing
        callers (``deprovision(environment)``) stay valid unchanged; the execution phase
        completion seam passes a callback that forwards the teardown lines to the
        screen terminal (Req. 2.2).

        Args:
            environment: The environment phase output (:class:`ProvisionedEnvironment`) whose
                environment must be deprovisioned — it carries the curated lab's
                ``compose_file`` and the campaign's ``target_containers``.
            on_log: Callback invoked for each :class:`LogLine` emitted by the
                teardown, in the order it comes out; *no-op* default for
                compatibility.
        """
        ...

    def prepare(self, campaign: str) -> ProvisioningResult:
        """Prepare/verify the environment of the *slug* ``campaign`` (environment compat.).

        Kept for the
        existing topology endpoints. The curation implementation **creates
        nothing** — it only verifies the isolation of the existing environment and
        exposes the topology.
        """
        ...


class CurationEnvironmentProvisioner:
    """Curation implementation of the :class:`EnvironmentProvisioner` seam.

    The two attackers (``caldera-attacker`` and ``kali-attacker``) come from the compose lab.
    Every target is dynamic: ``provision`` creates, per Run, the target containers and the
    internal target networks of the approved network plan, registers them in ``run_targets``,
    identifies them by Docker labels and judges every network change and the final pre-flight
    on a fresh live snapshot through the :class:`SafetyGate` ("cannot verify" is "not
    isolated"). See :meth:`provision` for the step order.

    ``prepare`` (the read-only compatibility path of the topology endpoints) verifies the
    latest Run of the campaign through :class:`TopologyService` and the gate, on a fresh live
    snapshot.

    It satisfies :class:`EnvironmentProvisioner` structurally, without explicit inheritance,
    and stamps ``curadoria_humana`` on the output (Req. 16.3).

    _Requirements: 5.4, 5.5, 5.7, 9.1, 9.8, 16.3_
    """

    def __init__(
        self,
        *,
        inspector: ContainerInspector | None = None,
        session_factory: Callable[[], Session] | None = None,
        caldera: CalderaLoader | None = None,
        compose_executor: ComposeExecutor | None = None,
        state_inspector: ContainerStateInspector | None = None,
        egress_window: EgressWindow | None = None,
        egress_prober: EgressProber | None = None,
        target_setup: TargetSetup | None = None,
        target_runtime: TargetRuntime | None = None,
        network_manager: LabNetworkManager | None = None,
        engine_query: DockerEngineQuery | None = None,
        safety_gate: SafetyGate | None = None,
        target_planner: TargetPlanner | None = None,
        target_preparer: TargetPreparer | None = None,
        network_allocator: NetworkAllocator | None = None,
        address_allocator: AddressAllocator | None = None,
        image_resolver_factory: Callable[[Session], ImageResolver] | None = None,
        image_inspector_factory: Callable[[Session], ImageInspector] | None = None,
        network_resolver_factory: Callable[[PhaseLogRecorder | None], NetworkPlanResolver]
        | None = None,
    ) -> None:
        """Assemble the curation provisioner with injectable dependencies.

        Args:
            inspector: **Read-only** Docker inspector used in the isolation check.
                ``None`` in production (the real adapter is built lazily by
                :func:`inspect_isolation` only when the check runs); the tests
                inject a fake inspector so as not to touch any daemon.
            session_factory: Callable returning a short-lived
                :class:`~sqlalchemy.orm.Session` used to resolve the Campaign's
                display name and load its curated Abilities/Adversary from the
                database. ``None`` in production: the application's
                ``SessionLocal`` is imported lazily on first use.
            caldera: Caldera client (:class:`CalderaLoader`) used to load the
                ordered Abilities and the Adversary (Req. 9.5). ``None`` in
                production — a real :class:`~app.services.caldera.CalderaClient` is
                built lazily only when the loading runs (the import never opens a
                socket); the tests inject a network-free *fake*.
            compose_executor: :class:`~app.services.environment.compose_executor.ComposeExecutor`
                seam used to **up**/**down** the contained ``docker-compose`` lab
                in streaming (Req. 3.1). ``None`` in production — a real
                :class:`~app.services.environment.compose_executor.DockerComposeExecutor`
                is built lazily by :meth:`_get_compose_executor` only when the
                provisioning runs (the import never opens a subprocess nor touches
                the daemon); the tests inject a subprocess-free *fake* (Req. 1.4,
                10.1).
            state_inspector: Read-only state/health inspector
                (:class:`~app.services.environment.health.ContainerStateInspector`)
                used by the ``aguardar_saude`` step (Req. 5.1). ``None`` in
                production — the health inspection is done via
                :func:`~app.services.environment.health.inspect_health`, which
                builds the real SDK adapter lazily only when no inspector is
                injected (never on import); the tests inject a daemon-free *fake*.
                Here it is only **stored** to be passed on to the health step in
                task 3.2.
            target_runtime: Creates, labels and removes the target containers and pulls
                images (``DockerCliTargetRuntime`` in production, built lazily).
            network_manager: Creates the per-Run internal target networks
                (``DockerCliLabNetworkManager`` in production, built lazily).
            engine_query: Read-only Docker Engine view used by the gate, the allocators
                and the lab drift check (``DockerSdkEngineQuery`` in production).
            safety_gate: The :class:`SafetyGate`. Built per Run with the Run's Phase_Log
                recorder as audit when not injected.
            target_planner, target_preparer, network_allocator, address_allocator,
            image_resolver_factory, image_inspector_factory, network_resolver_factory:
                Seams of the target steps. Each has a production default built lazily.
        """
        self._inspector = inspector
        self._session_factory = session_factory
        self._caldera = caldera
        self._compose_executor = compose_executor
        self._state_inspector = state_inspector
        self._egress_window = egress_window
        self._egress_prober = egress_prober
        self._target_setup = target_setup
        self._target_runtime = target_runtime
        self._network_manager = network_manager
        self._engine_query = engine_query
        self._safety_gate = safety_gate
        self._target_planner = target_planner
        self._target_preparer = target_preparer
        self._network_allocator = network_allocator
        self._address_allocator = address_allocator
        self._image_resolver_factory = image_resolver_factory
        self._image_inspector_factory = image_inspector_factory
        self._network_resolver_factory = network_resolver_factory

    def _open_session(self) -> Session:
        """Open a short-lived database session (lazy default: ``SessionLocal``)."""
        factory = self._session_factory
        if factory is None:
            from app.db.session import SessionLocal

            factory = SessionLocal
        return factory()

    def _campaign_name(self, campaign: str) -> str:
        """Display name of the Campaign for the topology (fallback: the slug itself).

        Read from ``campaigns.name`` of the curated campaigns; any database
        failure falls back to the slug (the topology is still displayed).
        """
        try:
            session = self._open_session()
            try:
                return list_curated_names(session).get(campaign, campaign)
            finally:
                session.close()
        except Exception:  # noqa: BLE001 -- display-name lookup falls back to the slug on any failure
            return campaign

    def origin(self) -> TranslationSource:
        """Stamp ``curadoria_humana`` on the environment phase output (Req. 16.3)."""
        return TranslationSource.HUMAN_CURATION

    def _get_caldera(self) -> CalderaLoader:
        """Return the Caldera client, building a real one lazily if needed.

        In production (``caldera is None``) a
        :class:`~app.services.caldera.CalderaClient` is built only here, on the
        first load — never on import, so importing this module never opens a
        socket. The tests inject a *fake* in the constructor and this path is not
        touched.
        """
        if self._caldera is None:
            # Local import: keeps the module importable without opening a
            # connection and avoids a circular import with the caldera package.
            from app.services.caldera import CalderaClient

            self._caldera = CalderaClient()
        return self._caldera

    def _get_compose_executor(self) -> ComposeExecutor:
        """Return the ``compose`` executor, building a real one lazily if needed.

        In production (``compose_executor is None``) a
        :class:`~app.services.environment.compose_executor.DockerComposeExecutor`
        is built only here, on the first need to up/down the lab — never on
        import, so importing this module never opens a subprocess nor touches the
        Docker daemon (friendly to Docker-less dev). The tests inject a *fake* in
        the constructor and this path is not touched (Req. 1.4, 3.1, 10.1).
        """
        if self._compose_executor is None:
            self._compose_executor = DockerComposeExecutor()
        return self._compose_executor

    def _build_deps(self, context: TargetProvisioningContext) -> PipelineDeps:
        """Assemble the collaborators of the target steps, using the injected ones first.

        The production defaults are built here, never on import, so importing this module
        never touches Docker or the database. ``DockerUnavailable`` propagates when the
        Docker Engine cannot be reached (the caller fails the step, fail-closed).
        """
        engine = self._engine_query or DockerSdkEngineQuery.from_env()
        store = RunTargetStore(self._open_session)
        recorder = context.recorder

        def audit(entry: dict[str, Any]) -> None:
            if recorder is not None:
                fields = {k: v for k, v in entry.items() if k != "type"}
                recorder.record(str(entry.get("type", "safety_snapshot")), **fields)

        gate = self._safety_gate or SafetyGate(
            engine, store, audit if recorder is not None else None
        )
        settings = get_settings()

        def default_resolver(chat_recorder: PhaseLogRecorder | None) -> NetworkPlanResolver:
            enabled = settings.network_plan_proposer_enabled
            return NetworkPlanResolver(
                proposer=NetworkPlanProposer(recorder=chat_recorder, enabled=enabled),
                validator=NetworkPlanValidator(),
                rules=RuleNetworkPlanner(),
                context_reader=DefaultReservedContextReader(self._open_session, engine),
                audit=NetworkPlanAudit(chat_recorder, session_factory=self._open_session),
                enabled=enabled,
            )

        return PipelineDeps(
            session_factory=self._open_session,
            planner=self._target_planner or RuleTargetPlanner(),
            image_resolver_factory=self._image_resolver_factory or (lambda s: ImageResolver(s)),
            image_inspector_factory=self._image_inspector_factory
            or (lambda s: DockerImageInspector(s)),
            decider=PreparationDecider(),
            preparer=self._target_preparer or TargetPreparer(),
            runtime=self._target_runtime or DockerCliTargetRuntime(),
            network_manager=self._network_manager or DockerCliLabNetworkManager(engine),
            network_allocator=self._network_allocator
            or NetworkAllocator(self._open_session, engine),
            address_allocator=self._address_allocator or AddressAllocator(self._open_session),
            engine=engine,
            gate=gate,
            targets_store=store,
            targets_writer=RunTargetWriter(self._open_session),
            image_usage=ImageUsageStore(self._open_session),
            network_resolver_factory=self._network_resolver_factory or default_resolver,
        )

    def _egress_window_for(self, run_id: int, gate: SafetyGate) -> EgressWindow:
        """Return the egress window of the Run, built with the real :class:`SafetyGate`.

        An injected window (tests) wins. The production window is created per Run because it
        carries the run id (egress network name) and the gate that approves every network
        change: it is never built without a gate (fail-closed).
        """
        if self._egress_window is not None:
            return self._egress_window
        return DockerEgressWindow(self._get_compose_executor(), gate, run_id=run_id)

    def _get_egress_prober(self) -> EgressProber:
        """Return the egress-prober seam, building the production one lazily.

        In production (``egress_prober is None``) a :class:`DockerEgressProber`
        wrapping the :meth:`_get_compose_executor` is built here, on the first
        need to positively verify the loss of egress during ``verificar_egresso``
        (subphase runtime_isolated) — never on import. The tests inject a *fake* and this path
        is not touched (Req. 3.2, 5.4, 5.5).
        """
        if self._egress_prober is None:
            self._egress_prober = DockerEgressProber(self._get_compose_executor())
        return self._egress_prober

    def _get_target_setup(self) -> TargetSetup:
        """Return the target-setup seam, building the production one lazily.

        In production (``target_setup is None``) a :class:`DockerTargetSetup`
        wrapping the :meth:`_get_compose_executor` is built here, on the first
        need to run the per-phase curated setup (``build_online`` of build_online and
        ``setup_offline`` of runtime_isolated) — never on import. The tests inject a *fake* and
        this path is not touched (Req. 2.3, 3.3).
        """
        if self._target_setup is None:
            self._target_setup = DockerTargetSetup(self._get_compose_executor())
        return self._target_setup

    @staticmethod
    def _ordered_abilities(case: CaseData) -> list[Any]:
        """Order the Campaign's Abilities by the Adversary's ``atomic_ordering`` (Req. 9.5).

        The attack flow order is materialized by the curated Adversary's
        ``atomic_ordering`` (the ``ability_id`` in execution order). It preserves
        that order; Abilities outside the ``atomic_ordering`` (defensive) go to the
        end, in the original order. Without ``atomic_ordering`` it falls back to
        the file's natural order.
        """
        ordering = case.atomic_ordering
        if not ordering:
            return list(case.abilities)

        by_id = {a.ability_id: a for a in case.abilities}
        ordered: list[Any] = []
        seen: set[str] = set()
        for ability_id in ordering:
            ability = by_id.get(ability_id)
            if ability is not None and ability_id not in seen:
                ordered.append(ability)
                seen.add(ability_id)
        # Abilities present in the file but absent from atomic_ordering (defensive).
        for ability in case.abilities:
            if ability.ability_id not in seen:
                ordered.append(ability)
                seen.add(ability.ability_id)
        return ordered

    @staticmethod
    def _ability_payloads(abilities: Sequence[Any]) -> list[Mapping[str, Any]]:
        """Build the ``POST /api/v2/abilities`` payloads from the Abilities.

        Sends the fields the Caldera v2 Ability schema uses; absent fields are
        omitted (Caldera fills its own defaults), except ``technique_name`` which
        the shared projection guarantees to be non-empty (this Caldera version
        raises ``KeyError: 'technique_name'`` otherwise — see
        ``ai-run-caldera-ability-technique-name``). Executors that expose
        ``model_dump`` are serialized, matching the previous behavior.

        Delegates to :func:`build_caldera_ability_payloads` so this provisioner
        and the ``OperationRunner`` share one projection and the same
        ``technique_name`` invariant.
        """
        # Local import keeps parity with the lazy CalderaClient import above and
        # avoids any import-order coupling with the caldera package.
        from app.services.caldera.ability_payload import build_caldera_ability_payloads

        def _normalize_executors(executors: Any) -> list[Any]:
            return [e.model_dump() if hasattr(e, "model_dump") else e for e in executors]

        return build_caldera_ability_payloads(abilities, executor_normalizer=_normalize_executors)

    @staticmethod
    def _adversary_payload(case: CaseData) -> Mapping[str, Any] | None:
        """Build the ``POST /api/v2/adversaries`` payload (v2 ``adversary_id``).

        Without a curated Adversary, it returns ``None`` — Caldera receives no
        group and the Abilities load still happens.
        """
        adversary = case.adversary
        if adversary is None:
            return None
        return {
            "adversary_id": adversary.id,
            "name": adversary.name or adversary.id,
            "description": adversary.description or "",
            "atomic_ordering": list(adversary.atomic_ordering),
        }

    def _load_abilities(self, params: EnvironmentParameters) -> bool:
        """Load the ordered Abilities + the curated Adversary into Caldera (Req. 9.5).

        Reads the curated Campaign by *slug* from the database
        (:func:`build_case_from_db`, network-free), orders the Abilities by the attack flow's
        ``atomic_ordering``, and pushes them to Caldera in order, followed by the
        Adversary. Fail-closed: if the Campaign does not load, there are no
        Abilities, or Caldera fails, it returns ``False`` (the environment phase does not
        complete) — it never brings down the provisioning (the topology and the
        isolation verdict are still displayed).

        It invokes no AI on any path (Req. 9.4). The only egress is the load into
        the lab's Caldera (not the public Internet).
        """
        try:
            session = self._open_session()
            try:
                if not is_curated(session, params.campaign_id):
                    # Slug outside the curated set: fail-closed, no Abilities loaded.
                    return False
                case = build_case_from_db(session, params.campaign_id)
            finally:
                session.close()
        except Exception:  # noqa: BLE001 -- database unavailable or unreadable: fail-closed
            # Database unavailable/unreadable: fail-closed.
            return False
        if not case.has_abilities:
            return False

        abilities = self._ordered_abilities(case)
        payloads = self._ability_payloads(abilities)
        if not payloads:
            return False

        try:
            caldera = self._get_caldera()
            caldera.load_abilities(payloads)
            adversary_payload = self._adversary_payload(case)
            if adversary_payload is not None:
                caldera.load_adversary(adversary_payload)
        except Exception:  # noqa: BLE001 -- Caldera unavailable or API error: fail-closed
            # Caldera unavailable/API error: fail-closed, the environment phase does not
            # complete, but the provisioning still returns the topology/isolation.
            return False
        return True

    @staticmethod
    def _setup_commands(
        params: EnvironmentParameters, pipeline: TargetPipeline, role_key: str
    ) -> list[str]:
        """The ``vulnerabilities`` setup commands of the hosts that name ``role_key``.

        Attacker hosts never get setup commands. A host label that names no planned role (or
        several) feeds no target, except when the plan has a single role: then every
        non-attacker host feeds it.
        """
        attackers = {h.name.lower() for h in FIXED_ATTACKERS} | {
            h.container.lower() for h in FIXED_ATTACKERS
        }
        commands: list[str] = []
        for host in params.hosts:
            names = {(host.label or "").lower(), (host.container or "").lower()}
            if names & attackers or (host.host_type or "").lower() == "attacker":
                continue
            if pipeline.role_for_host_label(host.label or "") != role_key:
                continue
            commands.extend(host.vulnerabilities)
        return commands

    def _fail_safe(
        self, egress: EgressWindow, container: str, *, on_log: Callable[[LogLine], None]
    ) -> None:
        """Best-effort close of a target's egress window on a failure path (Req. 11.5).

        No error path of build_online/runtime_isolated may leave a target with egress open.
        Any error while closing is swallowed: the goal is to not leave egress open, never to
        raise a secondary failure that masks the original cause.
        """
        on_log(
            LogLine(
                step="encerrar_egresso",
                stream="info",
                text=f"fail-safe: closing the egress window of {container}",
                subphase="build_online",
            )
        )
        with contextlib.suppress(Exception):
            egress.close(container, on_log=on_log)

    def _fail_safe_all(
        self,
        egress: EgressWindow,
        containers: list[str],
        *,
        on_log: Callable[[LogLine], None],
    ) -> None:
        """Best-effort close of every registered target's egress window (Req. 11.5)."""
        for container in containers:
            self._fail_safe(egress, container, on_log=on_log)

    def _run_subphases(
        self,
        params: EnvironmentParameters,
        pipeline: TargetPipeline,
        gate: SafetyGate,
        *,
        on_log: Callable[[LogLine], None],
    ) -> _SubphaseOutcome:
        """Run subphase build_online then runtime_isolated over the registered targets.

        The targets come from ``run_targets`` (``RunTargetStore``), never from a static map.
        Strict order: runtime_isolated only begins once build_online has completed for **all**
        targets. Every network change is followed by a ``SafetyGate`` check inside the egress
        window (detach, check, attach egress, check, detach egress, check) and after
        re-isolation (attached set equals the target's own planned ``(network, leased IP)``
        pairs, no other network, no egress). No error path leaves a target with egress open.

        build_online, per target: the ``runtime_online`` preparation steps and the ONLINE
        setup commands run inside the target's own egress window, one target at a time.
        runtime_isolated: re-isolate every target, probe every target (``egress_lost``), then
        apply the OFFLINE setup and the ``runtime_offline`` steps. Loading the Abilities is a
        separate step that runs after address binding.
        """
        records = pipeline.expected_targets()
        containers = [r.container_name for r in records]
        if not records:
            return _SubphaseOutcome.failure(
                "build_online",
                "no registered target to build online (fail-closed)",
                summary=SubphaseSummary(),
            )
        egress = self._egress_window_for(pipeline.run_id, gate)
        setup = self._get_target_setup()
        prober = self._get_egress_prober()
        executor = self._get_compose_executor()
        attack_nets = attack_networks_of(pipeline.run_id, pipeline.network_leases)
        commands = {
            r.role_key: classify_commands(self._setup_commands(params, pipeline, r.role_key))
            for r in records
        }

        # ===== build_online (Build, online) ============================
        try:
            for record in records:
                container = record.container_name
                on_log(
                    LogLine(
                        step="build_online",
                        stream="info",
                        text=f"build online of {container}: opening egress window",
                        subphase="build_online",
                    )
                )
                window = egress.open(container, attack_nets, on_log=on_log)
                if not window.opened:
                    self._fail_safe_all(egress, containers, on_log=on_log)
                    return _SubphaseOutcome.failure(
                        "build_online",
                        window.reason or f"failed to open the egress window of {container}",
                        summary=SubphaseSummary(),
                    )

                runtime_failure = pipeline.run_runtime_steps(
                    record, PreparationPhase.RUNTIME_ONLINE, executor
                )
                if runtime_failure is not None:
                    self._fail_safe_all(egress, containers, on_log=on_log)
                    return _SubphaseOutcome.failure(
                        runtime_failure.step,
                        runtime_failure.message,
                        summary=SubphaseSummary(),
                    )

                online = [c for c in commands[record.role_key] if c.phase is SetupPhase.ONLINE]
                applied = setup.apply(
                    container,
                    online,
                    SetupPhase.ONLINE,
                    on_log=on_log,
                    best_effort=True,
                )
                closed = egress.close(container, on_log=on_log)

                if applied.code != 0:
                    self._fail_safe_all(egress, containers, on_log=on_log)
                    return _SubphaseOutcome.failure(
                        "build_online",
                        f"failed to install the online prerequisites of "
                        f"{container} (code={applied.code})",
                        summary=SubphaseSummary(),
                    )
                if not closed.closed:
                    self._fail_safe_all(egress, containers, on_log=on_log)
                    return _SubphaseOutcome.failure(
                        "encerrar_egresso",
                        closed.reason or f"failed to close the egress window of {container}",
                        summary=SubphaseSummary(),
                    )
        except Exception as exc:  # noqa: BLE001 -- subphase failure is reported and the egress fail-safe runs
            self._fail_safe_all(egress, containers, on_log=on_log)
            return _SubphaseOutcome.failure(
                "build_online",
                f"unexpected failure in the build_online subphase: {exc}",
                summary=SubphaseSummary(),
            )

        # build_online completed for ALL targets; the egress window is closed everywhere.
        summary = SubphaseSummary(build_online_ok=True, egress_closed=True)

        # ===== runtime_isolated (Runtime, isolated) =====================
        # reisolar: attach exactly each target's planned networks with its leased address,
        # then require the gate to approve the live attachment set (Req. 10.6, 11.6).
        try:
            reisolate = getattr(egress, "reisolate", None)
            if reisolate is None:
                self._fail_safe_all(egress, containers, on_log=on_log)
                return _SubphaseOutcome.failure(
                    "reisolar",
                    "the egress window cannot verify re-isolation through the safety gate "
                    "(fail-closed)",
                    summary=summary,
                )
            for record in records:
                container = record.container_name
                try:
                    planned = pipeline.attachments_of(record)
                except ValueError as exc:
                    self._fail_safe_all(egress, containers, on_log=on_log)
                    return _SubphaseOutcome.failure("reisolar", str(exc), summary=summary)
                on_log(
                    LogLine(
                        step="reisolar",
                        stream="info",
                        text=(
                            f"reisolando {container}: "
                            + ", ".join(f"{net} ({ip})" for net, ip in planned)
                        ),
                        subphase="runtime_isolated",
                    )
                )
                result = reisolate(record, planned, on_log=on_log)
                if not result.reisolated:
                    self._fail_safe_all(egress, containers, on_log=on_log)
                    return _SubphaseOutcome.failure(
                        "reisolar",
                        result.reason or f"failed to re-isolate {container!r}",
                        summary=summary,
                    )
        except Exception as exc:  # noqa: BLE001 -- subphase failure is reported and the egress fail-safe runs
            self._fail_safe_all(egress, containers, on_log=on_log)
            return _SubphaseOutcome.failure(
                "reisolar",
                f"unexpected failure while re-isolating: {exc}",
                summary=summary,
            )

        # verificar_egresso: positively verify the loss of egress for ALL targets
        # BEFORE any offline setup (Req. 3.2, 5.4, 5.5). Fail-closed.
        verdicts: list[EgressVerdict] = []
        for container in containers:
            on_log(
                LogLine(
                    step="verificar_egresso",
                    stream="info",
                    text=f"checking the egress loss of {container}",
                    subphase="runtime_isolated",
                )
            )
            verdicts.append(prober.probe(container, on_log=on_log))
        summary = SubphaseSummary(
            build_online_ok=True,
            egress_closed=True,
            egress_verdicts=[
                EgressVerdictView(
                    container=v.container,
                    egress_lost=v.egress_lost,
                    conclusive=v.conclusive,
                    reason=v.reason or "",
                )
                for v in verdicts
            ],
        )
        if not egress_lost(verdicts):
            cause = self._egress_cause(verdicts)
            on_log(
                LogLine(
                    step="verificar_egresso",
                    stream="stderr",
                    text=cause,
                    subphase="runtime_isolated",
                )
            )
            return _SubphaseOutcome.failure("verificar_egresso", cause, summary=summary)
        summary = summary.model_copy(update={"egress_lost_verified": True})

        # setup_offline: the ``runtime_offline`` steps and the OFFLINE commands per target.
        for record in records:
            container = record.container_name
            offline = [c for c in commands[record.role_key] if c.phase is SetupPhase.OFFLINE]
            on_log(
                LogLine(
                    step="setup_offline",
                    stream="info",
                    text=f"aplicando o setup offline de {container}",
                    subphase="runtime_isolated",
                )
            )
            runtime_failure = pipeline.run_runtime_steps(
                record, PreparationPhase.RUNTIME_OFFLINE, executor
            )
            if runtime_failure is not None:
                return _SubphaseOutcome.failure(
                    runtime_failure.step, runtime_failure.message, summary=summary
                )
            applied = setup.apply(
                container,
                offline,
                SetupPhase.OFFLINE,
                on_log=on_log,
                best_effort=True,
            )
            if applied.code != 0:
                return _SubphaseOutcome.failure(
                    "setup_offline",
                    f"failed to apply the offline setup of {container} (code={applied.code})",
                    summary=summary,
                )
        summary = summary.model_copy(update={"offline_applied": True})

        return _SubphaseOutcome(summary=summary)

    @staticmethod
    def _egress_cause(verdicts: list[EgressVerdict]) -> str:
        """Derive the readable cause of an egress-verification failure (Req. 5.5, 8.1).

        Identifies the hosts that still have egress (``egress_lost=False``) or whose
        probe was inconclusive (``conclusive=False``, treated as egress present,
        fail-closed). An empty list of verdicts fails closed with its own message.
        """
        if not verdicts:
            return "no target host probed; the egress check fails fail-closed (empty list)"
        offenders = [
            f"{v.container} ({v.reason or ('egress present' if not v.egress_lost else 'inconclusive')})"
            for v in verdicts
            if not (v.egress_lost and v.conclusive)
        ]
        return "egress not proven lost: " + "; ".join(offenders)

    @staticmethod
    def _read_live_lab_config(engine: DockerEngineQuery) -> LiveLabConfig:
        """Read the live attacker-plane and mgmt subnets and the attacker addresses.

        A missing network or container reads as ``None`` (not a difference). An object that
        exists but whose value cannot be read reads as a marker string that never equals the
        setting, so it counts as drift (fail-closed). ``DockerUnavailable`` propagates.
        """

        return read_live_lab_config(engine)

    @staticmethod
    def _drift_message(drifts: Sequence[LabConfigDrift]) -> str:
        """One line naming each setting, its configured value, the live value and the remedy."""
        details = "; ".join(
            f"{d.setting}: configured {d.configured}, live {d.live}" for d in drifts
        )
        return (
            f"lab_config_drift: {details}. Remedy: set the value back in the repository-root "
            "`.env`, or run `docker compose down` in ops/docker and start a new Run so Docker "
            "recreates the network."
        )

    def _check_lab_drift(
        self, engine: DockerEngineQuery, *, on_log: Callable[[LogLine], None]
    ) -> StepFailure | None:
        """Compare the live lab ranges with the settings, right after ``compose up``.

        Fails closed: when the Engine cannot be read the lab is not claimed consistent.
        """
        step = "subir_conteineres"
        try:
            drifts = diff_lab_config(self._read_live_lab_config(engine))
        except DockerUnavailable as exc:
            message = f"cannot verify the lab configuration: docker engine unreachable ({exc})"
            on_log(LogLine(step=step, stream="stderr", text=message))
            return StepFailure(step, message, cause="docker_unavailable")
        if not drifts:
            return None
        message = self._drift_message(drifts)
        on_log(LogLine(step=step, stream="stderr", text=message))
        return StepFailure(step, message, cause="lab_config_drift")

    @staticmethod
    def _safe_views(pipeline: TargetPipeline | None) -> list[TargetView]:
        """The registered targets for the output. A read failure gives no target (fail-closed)."""
        if pipeline is None:
            return []
        try:
            return pipeline.target_views()
        except Exception:  # noqa: BLE001 -- no targets in the output means ``ready`` is False
            return []

    @staticmethod
    def _mark_failed(pipeline: TargetPipeline | None) -> None:
        if pipeline is not None:
            with contextlib.suppress(Exception):
                pipeline.mark_failed()

    def provision(
        self,
        params: EnvironmentParameters,
        *,
        on_log: Callable[[LogLine], None] = lambda _l: None,
        context: TargetProvisioningContext | None = None,
    ) -> ProvisionedEnvironment:
        """Provision the Run's dynamic targets as a streaming **pipeline of steps**.

        Order (each step returns early with ``failed_step`` and the cause on failure):

        1. ``subir_conteineres`` — ``compose up`` of the two attackers, then the
           Lab_Config_Drift check on the live subnets and attacker addresses (cause
           ``lab_config_drift``), before any target network exists.
        2. ``plan_targets``, ``resolve_image``, ``inspect_image``, ``decide_preparation``,
           ``prepare_target`` — one image per target, inspected and prepared if needed.
        3. ``plan_networks`` — the network plan: the agent proposes, the validator decides
           (cause ``network_plan_invalid`` when even the rules plan is rejected).
        4. ``allocate_networks``, ``create_networks``, ``allocate_addresses``,
           ``create_targets`` — loops over the approved plan's networks and over each
           target's own planned networks (no step assumes two networks).
        5. ``aguardar_saude`` — health of the registered targets.
        6. ``build_online``, ``encerrar_egresso``, ``reisolar``, ``verificar_egresso``,
           ``setup_offline`` — per registered target, each network change checked by the gate.
        7. ``bind_addresses`` — role tokens become leased addresses.
        8. ``carregar_abilities`` — only after binding.
        9. ``verificar_isolamento`` — the gate's pre-flight over the union of expected and
           discovered targets and networks. Only an approved pre-flight moves the targets to
           ``isolated_verified``, which :attr:`ProvisionedEnvironment.ready` requires.

        Nothing is verified from a static map: a read that fails is "not isolated".

        Args:
            params: The operationalization phase output.
            on_log: Callback for each :class:`LogLine`, in order.
            context: Run-scoped input (run id, Plan_Seed, Step_Arguments, recorder). Without
                it the call fails closed at ``plan_targets`` before touching Docker.
        """
        pipeline: TargetPipeline | None = None

        def _output(
            *,
            isolation: IsolationResult | None = None,
            health: HealthSummary | None = None,
            loaded_abilities: bool = False,
            subphases: SubphaseSummary | None = None,
            failed_step: str | None = None,
            error_message: str | None = None,
            failure_cause: str | None = None,
        ) -> ProvisionedEnvironment:
            """Build the typed output, filling the summaries not yet computed."""
            targets = self._safe_views(pipeline)
            return ProvisionedEnvironment(
                campaign_id=params.campaign_id,
                platform=params.platform,
                target_containers=[t.container_name for t in targets],
                run_id=context.run_id if context is not None else None,
                targets=targets,
                target_plan_hash=(pipeline.plan.plan_hash or None) if pipeline else None,
                bound_commands=dict(pipeline.bound_commands) if pipeline else {},
                compose_file=compose_path(),
                isolation=(
                    IsolationSummary.from_isolation_result(isolation)
                    if isolation is not None
                    else IsolationSummary()
                ),
                health=health if health is not None else HealthSummary(),
                loaded_abilities=loaded_abilities,
                subphases=subphases if subphases is not None else SubphaseSummary(),
                origin=self.origin(),
                failed_step=failed_step,
                error_message=error_message,
                failure_cause=failure_cause,
            )

        if context is None:
            message = (
                "no target provisioning context (run id and plan seed) was supplied; "
                "nothing was started"
            )
            on_log(LogLine(step="plan_targets", stream="stderr", text=message))
            return _output(
                failed_step="plan_targets",
                error_message=message,
                failure_cause="missing_target_context",
            )

        # --- Step 1: subir_conteineres (docker compose up -d --wait) — Req. 3.1.
        up_result = self._get_compose_executor().up(compose_path(), on_log=on_log)
        if up_result.code != 0:
            # A build failure (step ``construir_imagens``) is its own step; the
            # executor's last line already names the service that failed.
            if up_result.lines and up_result.lines[-1].step == "construir_imagens":
                return _output(
                    failed_step="construir_imagens",
                    error_message=up_result.lines[-1].text,
                )
            cause = self._up_cause(up_result)
            return _output(failed_step="subir_conteineres", error_message=cause)

        try:
            deps = self._build_deps(context)
        except (DockerUnavailable, RuntimeError, OSError) as exc:
            message = f"cannot read the Docker Engine: {exc}"
            on_log(LogLine(step="subir_conteineres", stream="stderr", text=message))
            return _output(
                failed_step="subir_conteineres",
                error_message=message,
                failure_cause="docker_unavailable",
            )

        # --- Lab_Config_Drift, before plan_targets and before any target network (Req. 19.9).
        drift = self._check_lab_drift(deps.engine, on_log=on_log)
        if drift is not None:
            return _output(
                failed_step=drift.step, error_message=drift.message, failure_cause=drift.cause
            )

        active = TargetPipeline(deps, context, params.campaign_id, on_log=on_log)
        pipeline = active

        # --- Steps 2 to 4: plan_targets ... create_targets.
        sequence: tuple[Callable[[], StepFailure | None], ...] = (
            lambda: active.plan_targets(params),
            active.resolve_image,
            active.inspect_image,
            active.decide_preparation,
            active.prepare_target,
            active.plan_networks,
            active.allocate_networks,
            active.create_networks,
            active.allocate_addresses,
            active.create_targets,
        )
        for run_step in sequence:
            failure = run_step()
            if failure is not None:
                on_log(LogLine(step=failure.step, stream="stderr", text=failure.message))
                self._mark_failed(active)
                return _output(
                    failed_step=failure.step,
                    error_message=failure.message,
                    failure_cause=failure.cause,
                )

        # --- Step 5: aguardar_saude (running + healthy, read-only) — Req. 5.1.
        containers = [r.container_name for r in active.expected_targets()]
        health = self._check_health(containers, on_log=on_log)
        if not health.approved:
            cause = self._health_cause(health)
            self._mark_failed(active)
            return _output(health=health, failed_step="aguardar_saude", error_message=cause)

        # --- Step 6: build_online / runtime_isolated over the registered targets.
        subphase_outcome = self._run_subphases(params, active, deps.gate, on_log=on_log)
        if subphase_outcome.failed_step is not None:
            # The fail-safe inside ``_run_subphases`` already closed every egress window, so no
            # target is left with egress open (Req. 11.5).
            self._mark_failed(active)
            return _output(
                health=health,
                subphases=subphase_outcome.summary,
                failed_step=subphase_outcome.failed_step,
                error_message=subphase_outcome.error_message,
            )
        subphases = subphase_outcome.summary

        # --- Step 7: bind_addresses — no abilities are loaded when a token is left (Req. 4.4).
        on_log(
            LogLine(
                step="bind_addresses",
                stream="info",
                text="Binding the role tokens to the leased addresses",
            )
        )
        bind_failure = active.bind_addresses()
        if bind_failure is not None:
            on_log(LogLine(step=bind_failure.step, stream="stderr", text=bind_failure.message))
            self._mark_failed(active)
            return _output(
                health=health,
                subphases=subphases,
                failed_step=bind_failure.step,
                error_message=bind_failure.message,
            )

        # --- Step 8: carregar_abilities (ordered Abilities + Adversary into Caldera).
        on_log(
            LogLine(
                step="carregar_abilities",
                stream="info",
                text="carregando as Abilities ordenadas e o Adversary no Caldera",
                subphase="runtime_isolated",
            )
        )
        loaded_abilities = self._load_abilities(params)
        if not loaded_abilities:
            cause = (
                "failed to load the Abilities into Caldera "
                "(Caldera unavailable, API error or missing artifact)"
            )
            on_log(
                LogLine(
                    step="carregar_abilities",
                    stream="stderr",
                    text=cause,
                    subphase="runtime_isolated",
                )
            )
            self._mark_failed(active)
            return _output(
                health=health,
                subphases=subphases,
                failed_step="carregar_abilities",
                error_message=cause,
            )

        # --- Final gate: verificar_isolamento over the union of expected and discovered.
        on_log(
            LogLine(
                step="verificar_isolamento",
                stream="info",
                text="Verifying the isolation of the target containers (live snapshot)",
            )
        )
        isolation = self._check_isolation(active, deps.gate)
        if not isolation.passed:
            cause = self._isolation_cause(isolation)
            on_log(LogLine(step="verificar_isolamento", stream="stderr", text=cause))
            self._mark_failed(active)
            return _output(
                isolation=isolation,
                health=health,
                loaded_abilities=loaded_abilities,
                subphases=subphases,
                failed_step="verificar_isolamento",
                error_message=cause,
            )
        on_log(
            LogLine(
                step="verificar_isolamento",
                stream="info",
                text="Isolation approved for all target containers",
            )
        )
        active.mark_isolated()

        # --- Completion: every prerequisite passed and every target is isolated_verified.
        return _output(
            isolation=isolation,
            health=health,
            loaded_abilities=loaded_abilities,
            subphases=subphases,
        )

    @staticmethod
    def _up_cause(result: CommandResult) -> str:
        """Derive the readable cause of the up failure, from the last error line (Req. 3.5, 7.2).

        Looks for the last ``stderr`` line emitted by the ``up`` (screen ↔ console
        consistency — Req. 7.5); in its absence (all in ``stdout``) it uses the
        last output line; with no line, it reports the exit code.
        """
        stderr = [line.text for line in result.lines if line.stream == "stderr"]
        if stderr:
            last = stderr[-1]
        else:
            output = [line.text for line in result.lines if line.stream in ("stdout", "stderr")]
            last = output[-1] if output else ""
        prefix = f"failed to bring up the containers (code {result.code})"
        return f"{prefix}: {last}" if last else prefix

    def _check_health(
        self, containers: list[str], *, on_log: Callable[[LogLine], None]
    ) -> HealthSummary:
        """Confirm the target containers' health (read-only) emitting lines (Req. 5.1).

        Reuses :func:`~app.services.environment.health.inspect_health` with the
        injected ``state_inspector`` (a *fake* in the tests; the real SDK adapter
        built lazily in production when ``None``). It is **read-only** — it never
        starts/stops/modifies containers (Req. 9.2). It emits one ``info`` start
        line and one line per container with the verdict, so the screen terminal
        reflects the result (Req. 2.4).
        """
        on_log(
            LogLine(
                step="aguardar_saude",
                stream="info",
                text="Confirming the health of the target containers (running + healthy)",
            )
        )
        health = inspect_health(containers, self._state_inspector)
        for verdict in health.verdicts:
            if verdict.approved:
                text = f"{verdict.container}: healthy"
                stream = "stdout"
            else:
                text = f"{verdict.container}: {verdict.reason or 'unhealthy'}"
                stream = "stderr"
            on_log(LogLine(step="aguardar_saude", stream=stream, text=text))
        return health

    @staticmethod
    def _health_cause(health: HealthSummary) -> str:
        """Derive the readable cause of the health failure (Req. 5.1, 7.2).

        Identifies the unhealthy container(s) and the reason, consistent with the
        ``stderr`` lines emitted in the step (Req. 7.5). Fail-closed: an empty list
        of containers fails with no verdicts — it reports that.
        """
        unhealthy = health.unhealthy
        if not unhealthy:
            return "no target container to verify; the health check fails fail-closed (empty list)"
        parts = [f"{v.container} ({v.reason or 'unhealthy'})" for v in unhealthy]
        return "unhealthy containers: " + "; ".join(parts)

    @staticmethod
    def _isolation_cause(isolation: IsolationResult) -> str:
        """Derive the readable cause of the isolation failure (Req. 5.3, 7.4).

        Identifies the non-isolated container(s) and the reason(s), for the
        screen's failure message and the console's ``stderr`` line (Req. 7.4,
        7.5). Fail-closed: with no verdicts (empty list) it fails — it reports that.
        """
        non_isolated = [v for v in isolation.verdicts if not v.isolated]
        if not non_isolated:
            return (
                "no target container to verify; the isolation check fails fail-closed (empty list)"
            )
        parts = [f"{v.container} ({'; '.join(v.reasons) or 'not isolated'})" for v in non_isolated]
        return "non-isolated containers: " + "; ".join(parts)

    def _check_isolation(self, pipeline: TargetPipeline, gate: SafetyGate) -> IsolationResult:
        """Isolation pre-flight through the gate, fail-closed (Req. 10.7, 10.11, 10.12).

        Takes a fresh live snapshot and judges the union of the expected and the discovered
        targets and networks. Any failure to read the expected state or the Engine is "not
        isolated": a verdict is never invented from a static map.
        """
        try:
            snap = gate.snapshot(pipeline.run_id, SafetyDecisionPoint.ISOLATION_PREFLIGHT)
            return gate.check_isolation(
                snap,
                pipeline.expected_targets(),
                pipeline.network_leases,
                pipeline.plan.networks,
                pipeline.address_leases,
            )
        except Exception as exc:  # noqa: BLE001 -- an unreadable expected state is "not isolated"
            from app.services.containment import ContainerIsolationVerdict

            return IsolationResult(
                passed=False,
                verdicts=(
                    ContainerIsolationVerdict(
                        container=f"run-{pipeline.run_id}",
                        isolated=False,
                        reasons=(f"cannot verify isolation: {type(exc).__name__}: {exc}",),
                        unverifiable=True,
                    ),
                ),
            )

    def deprovision(
        self,
        environment: ProvisionedEnvironment,
        *,
        on_log: Callable[[LogLine], None] = lambda _l: None,
    ) -> DeprovisioningResult:
        """Teardown of the campaign environment — an actual ``compose down`` (Req. 8).

        At the end of the execution phase the lab that was **brought up** for the campaign is
        actually torn down: curation calls :meth:`ComposeExecutor.down`
        (``docker compose -f <compose> down``) to stop/remove the lab containers
        and free the hardware resources (Req. 8.1, 8.2). The teardown is driven by
        the **same** provisioning seam, keeping the origin coherent
        (``curadoria_humana`` — Req. 8.3).

        The ``compose`` file comes from the provisioned ``environment`` itself
        (``environment.compose_file``), falling back to :func:`compose_path` when
        the output does not carry it. Each ``down`` output line is pushed through
        ``on_log`` in near-real time, so the screen terminal reflects the teardown
        (Req. 2.2).

        Besides the ``compose down``, the teardown also **sweeps the ephemeral
        egress network** (:func:`~app.services.environment.egress.egress_network_for`)
        that subphase build_online may have created and that could have survived an error
        (Req. 10.2) — covering what build_online/runtime_isolated created, not just the base lab. The
        sweep is best-effort: it never crashes the teardown, and a
        *not-found* network (already gone, the happy path) is treated as success,
        not a residue. The removal runs through the
        :meth:`ComposeExecutor.remove_network` operation; legacy ``up``/``down``-
        only executors (injected by the earlier environment-phase suites) predate it, so a
        ``hasattr`` guard skips the sweep gracefully for them.

        It maps the teardown outcome to the typed :class:`DeprovisioningResult`:

        Teardown order (Decision E, Req. 14.1-14.8), all of it found by Docker label:

        1. remove the target containers of the Run, then its ``sticks.managed`` and
           ``sticks.run_id`` volumes (never a protected one);
        2. release the address leases of the containers confirmed removed;
        3. for every Target_Network of the Run (variable count): detach Kali, remove the
           network, release its Network_Lease once confirmed removed;
        4. remove the per-Run Egress_Network, then ``compose down`` for the attackers.

        Images are never removed. An unreadable Docker Engine confirms nothing, so no lease
        is released and the resources are reported as remaining.

        - everything removed ⇒ ``deprovisioned=True`` with no remaining resources.
        - anything left (a container, volume, network, the egress network or the attackers)
          ⇒ ``deprovisioned=False`` with the ``remaining_resources`` and a readable
          ``message``, so the report tells the Researcher what stayed up.

        Args:
            environment: The environment phase output whose environment must be
                deprovisioned — it carries the campaign's ``compose_file`` and
                ``target_containers``.
            on_log: Callback for each teardown :class:`LogLine`, in order; *no-op*
                default for compatibility.

        Returns:
            The :class:`DeprovisioningResult` — ``deprovisioned=True`` on success,
            or ``deprovisioned=False`` with the ``remaining_resources`` and the
            cause when the ``down`` fails.
        """
        compose_file = environment.compose_file or compose_path()
        executor = self._get_compose_executor()

        # 1) Run-scoped resources, found by label: target containers, Run_Volumes, address
        #    leases, then every Target_Network with its Network_Lease (Req. 14.1-14.6).
        remaining: list[str] = []
        causes: list[str] = []
        if environment.run_id is not None:
            teardown_failure = self._teardown_run_resources(environment, on_log=on_log)
            remaining.extend(teardown_failure[0])
            causes.extend(teardown_failure[1])

        # 2) The per-Run Egress_Network, then ``compose down`` for the attackers. Images stay.
        # The egress sweep is best-effort and a "network not found" is SUCCESS. Legacy
        # executors (``up``/``down``-only fakes) predate ``remove_network``; the ``hasattr``
        # guard skips the sweep for them.
        egress_name = (
            egress_network_for(environment.run_id) if environment.run_id is not None else None
        )
        if egress_name is not None and hasattr(executor, "remove_network"):
            egress_result = executor.remove_network(egress_name, on_log=on_log)
            if egress_result.code != 0 and not self._network_already_gone(egress_result):
                remaining.append(egress_name)
                causes.append(self._egress_removal_cause(egress_result, egress_name))

        result = executor.down(compose_file, on_log=on_log)
        if result.code != 0:
            # The attackers are what ``compose down`` removes; the targets were handled above.
            remaining.extend(host.container for host in FIXED_ATTACKERS)
            causes.append(self._down_cause(result))

        if not remaining:
            return DeprovisioningResult(
                deprovisioned=True,
                remaining_resources=[],
                origin=self.origin(),
                message="Environment deprovisioned: lab containers removed.",
            )

        # Everything that failed to go away is reported to the Researcher (Req. 14.8). The
        # origin stays coherent (``curadoria_humana`` — Req. 10.1).
        return DeprovisioningResult(
            deprovisioned=False,
            remaining_resources=remaining,
            origin=self.origin(),
            message="; ".join(c for c in causes if c),
        )

    def _build_lab_teardown(self) -> LabTeardown:
        """Build the Run-scoped teardown over the injected seams. Raises ``DockerUnavailable``."""
        engine = self._engine_query or DockerSdkEngineQuery.from_env()
        return LabTeardown(
            engine=engine,
            runtime=self._target_runtime or DockerCliTargetRuntime(),
            networks=self._network_manager or DockerCliLabNetworkManager(engine),
            address_allocator=self._address_allocator or AddressAllocator(self._open_session),
            network_allocator=self._network_allocator
            or NetworkAllocator(self._open_session, engine),
            target_store=RunTargetStore(self._open_session),
            target_writer=RunTargetWriter(self._open_session),
        )

    def _teardown_run_resources(
        self, environment: ProvisionedEnvironment, *, on_log: Callable[[LogLine], None]
    ) -> tuple[list[str], list[str]]:
        """Remove the labeled targets, volumes and target networks; return ``(remaining, causes)``.

        An unreadable Docker Engine confirms nothing: the registered target containers are
        reported as remaining and no lease is released (Req. 14.8).
        """
        run_id = environment.run_id
        assert run_id is not None  # noqa: S101 -- checked by the caller
        try:
            report = self._build_lab_teardown().teardown_run(run_id, on_log=on_log)
        except DockerUnavailable as exc:
            names = list(environment.target_containers) or [f"resources of run {run_id}"]
            return names, [f"cannot remove the lab resources: docker engine unreachable ({exc})"]
        return report.remaining, report.causes

    @staticmethod
    def _network_already_gone(result: CommandResult) -> bool:
        """Tell whether a failed ``remove_network`` only means the net was already gone.

        The egress sweep is best-effort: an ephemeral network that **never
        survived** (the happy path closed it in runtime_isolated) makes ``docker network rm``
        fail with a *not-found* message — which is **not** a residue (Req. 10.2).
        This inspects the emitted lines for the daemon's "not found"/"no such
        network" marker; when present, the caller treats the removal as a success.
        """
        for line in result.lines:
            lowered = line.text.lower()
            if "not found" in lowered or "no such network" in lowered:
                return True
        return False

    @staticmethod
    def _egress_removal_cause(result: CommandResult, network: str) -> str:
        """Derive the readable cause of a failed egress-network removal (Req. 10.3).

        Mirrors :meth:`_down_cause`: it uses the last ``stderr`` line emitted by
        the ``remove_network`` (screen ↔ console consistency), falling back to the
        last output line and then to the bare exit code, so the report names what
        kept the ephemeral egress network provisioned.
        """
        stderr = [line.text for line in result.lines if line.stream == "stderr"]
        if stderr:
            last = stderr[-1]
        else:
            output = [line.text for line in result.lines if line.stream in ("stdout", "stderr")]
            last = output[-1] if output else ""
        prefix = f"failed to remove the ephemeral egress network {network!r} (code {result.code})"
        return f"{prefix}: {last}" if last else prefix

    @staticmethod
    def _down_cause(result: CommandResult) -> str:
        """Derive the readable cause of the down failure, from the last error line (Req. 8.4).

        Mirrors :meth:`_up_cause`: it looks for the last ``stderr`` line emitted by
        the ``down`` (screen ↔ console consistency — Req. 7.5); in its absence (all
        in ``stdout``) it uses the last output line; with no line, it reports only
        the exit code.
        """
        stderr = [line.text for line in result.lines if line.stream == "stderr"]
        if stderr:
            last = stderr[-1]
        else:
            output = [line.text for line in result.lines if line.stream in ("stdout", "stderr")]
            last = output[-1] if output else ""
        prefix = f"failed to deprovision the containers (code {result.code})"
        return f"{prefix}: {last}" if last else prefix

    def prepare(self, campaign: str) -> ProvisioningResult:
        """Verify the isolation of the campaign's latest Run and expose its topology (read-only).

        The topology and the verdict come from :class:`TopologyService`: the Run_Targets and
        the Network_Leases of the latest Run of the campaign, judged by the
        :class:`SafetyGate` on a **fresh live snapshot** (the union of the expected and the
        discovered targets and networks). **It creates and starts nothing.** The environment
        is ``ready`` iff ``isolated``.

        Fail-closed: a campaign with no Run with targets has nothing to verify, so it is not
        ready. When the Docker Engine cannot be read, the planned hosts are shown with the
        verification ``unverifiable`` and the result is not isolated. No path invents an
        "isolated" verdict from a static map.

        It invokes no AI on any path (Req. 5.5, 5.7).
        """
        service = TopologyService(
            session_factory=self._open_session,
            engine=self._engine_query,
            gate=self._safety_gate,
        )
        result = service.resolve(campaign, self._campaign_name(campaign))
        topology = result.topology
        isolation = result.isolation
        if isolation is None:
            # Nothing registered for the campaign: there is no environment to approve.
            from app.services.containment import ContainerIsolationVerdict

            isolation = IsolationResult(
                passed=False,
                verdicts=(
                    ContainerIsolationVerdict(
                        container=f"campaign-{campaign}",
                        isolated=False,
                        reasons=("no run with targets: nothing to verify (fail-closed)",),
                    ),
                ),
            )
        # ``isolated`` of the topology is already false unless verified live and passed.
        isolated = topology.isolated and isolation.passed

        return ProvisioningResult(
            campaign_id=campaign,
            ready=isolated,
            isolated=isolated,
            isolation=isolation,
            topology=topology,
        )


__all__ = [
    "CalderaLoader",
    # typed the environment phase output DTOs (task 7.1)
    "ContainerVerdict",
    "CurationEnvironmentProvisioner",
    # teardown result at the end of the execution phase (task 8.4)
    "DeprovisioningResult",
    # environment-phase subphase DTOs (task 6)
    "EgressVerdictView",
    "EnvironmentProvisioner",
    "IsolationSummary",
    "ProvisionedEnvironment",
    # seam + compat. result (environment phase) + curation
    "ProvisioningResult",
    "SubphaseSummary",
    # dynamic targets
    "TargetProvisioningContext",
    "TargetView",
]
