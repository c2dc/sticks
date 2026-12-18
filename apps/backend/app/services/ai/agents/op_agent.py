"""Operationalization phase ``AiOperationalizer`` — the ``ai_generated`` operationalization agent.

This module hosts :class:`AiOperationalizer`, the AI implementation of the
Operationalization phase :class:`~app.services.environment.operationalizer.OperationalizerByOrigin`
seam (task 7.2). It is the **command-semantics core** of the agent system and the
first shippable agent: it plugs into the *existing* per-origin seam with no change
to the seam signature, exactly like the curation implementation
(the former curated operationalizer).

What it does (Req. 2.2, 2.4, 2.5, 8.1):

* ``origin()`` stamps :attr:`TranslationSource.AI_GENERATED` (``"ai_generated"``) on
  everything it produces — the ``ProducedOperationalization.origin`` and the
  derived ``EnvironmentParameters.origin``.
* ``operationalize(campaign, flow)`` walks the Flow phase :class:`FlowView`, and for
  each node's ATT&CK technique **selects and parametrizes** concrete Atomic Red
  Team commands (via the ``tool_atomic_lookup`` command pool), assembles the two
  separate Operationalization phase artifacts — the ordered Abilities (``OperationalizationOutput``) and the
  derived :class:`EnvironmentParameters` — and returns them in a
  :class:`ProducedOperationalization` with ``origin=ai_generated``.

Boundaries (safety, Req. 8.1):

The agent only **proposes**. Every command it emits remains subject to the
*unchanged* downstream containment check — this agent never executes anything,
never touches the host, and runs no shell. It self-checks each proposed command
with the containment parser (``tool_parse_command``) purely to avoid proposing a
command the downstream gate would reject; the gate itself stays authoritative.

Laziness (Req. 1.7):

The LLM chat model, the RAG :class:`ExperienceMemory` priming, the tool wrappers
and every heavy dependency are **injected lazily** — the constructor only stores
what it is handed, and each collaborator is resolved *inside* the methods, so
importing this module opens no socket, spawns no subprocess, and touches no
database. When a collaborator is not injected it is resolved from the default
lazy factories/wrappers on first use; the agent still degrades to a deterministic
selection when no LLM/RAG is available, so it remains usable (and testable)
without a live LLM server endpoint.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from app.models.enums import AgentPhase, TranslationSource
from app.services.environment.operationalizer import ProducedOperationalization

if TYPE_CHECKING:  # pragma: no cover - typing only, no runtime import
    from app.services.ai.address_placeholders import PlaceholderTable
    from app.services.ai.memory import ExperienceMemory
    from app.services.ai.state import AgentState
    from app.services.emulation.views import OperationalizationOutput
    from app.services.environment.operationalization import (
        EnvironmentParameters,
        TargetHost,
    )
    from app.services.environment.requirements import (
        NegotiationResult,
        Objection,
        TechniqueEnvironmentRequirements,
    )
    from app.services.environment.target_plan import TargetPlan
    from app.services.flow.flow_view import FlowView

__all__ = ["AiOperationalizer"]

_PLACEHOLDER_RE = re.compile(r"#\{[^}]*\}")

#: Default cap on how many Atomic Red Team candidates per technique enter the
#: prompt/selection (design D15). A technique such as T1105 can carry dozens of
#: candidates; without a cap the prompt grows with the pool size and risks
#: outgrowing the context window of smaller local profiles. This is a starting
#: point without measurement (task 16.4 of the ``interactive-emulation-run``
#: spec); the registered findings in ``design.md`` may revise it.
DEFAULT_MAX_COMMANDS_PER_TECHNIQUE = 5
MAX_COMMANDS_PER_TECHNIQUE_ENV_VAR = "OPERATIONALIZATION_MAX_COMMANDS_PER_TECHNIQUE"

#: Default number of adjustment rounds in the `op_agent`/`env_agent` negotiation
#: (design D14). `0` evaluates once and never adjusts.
DEFAULT_NEGOTIATION_MAX_ROUNDS = 1
NEGOTIATION_MAX_ROUNDS_ENV_VAR = "OPERATIONALIZATION_NEGOTIATION_MAX_ROUNDS"

#: First port tried when an objection forces a port change; later ports count up.
_FALLBACK_PORT_START = 18000

#: Commands the agent creates when no Atomic candidate fits the Linux target.
_CREATE_EXECUTORS = frozenset({"sh", "bash"})
_CREATED_PLATFORM = "linux"
_CREATED_SOURCE = "agent_generated"


def _has_leftover_tokens(command: str) -> bool:
    """True when a Final_Command still holds ``#{name}`` or PathToAtomicsFolder."""
    return bool(_PLACEHOLDER_RE.search(command)) or "PathToAtomicsFolder" in command


def max_commands_per_technique() -> int:
    """Configured pool cap per technique (``OPERATIONALIZATION_MAX_COMMANDS_PER_TECHNIQUE``).

    Non-negative integer setting, same reading rule as the project's other
    ``_MIN``/``_MAX`` environment variables (:func:`app.services.ingestion.workdir.read_env_int`):
    unset, empty or invalid falls back to :data:`DEFAULT_MAX_COMMANDS_PER_TECHNIQUE`.
    A configured ``0`` disables truncation (the whole pool is kept).
    """
    from app.services.ingestion.workdir import read_env_int

    return read_env_int(MAX_COMMANDS_PER_TECHNIQUE_ENV_VAR, DEFAULT_MAX_COMMANDS_PER_TECHNIQUE)


def negotiation_max_rounds() -> int:
    """Configured negotiation limit (`OPERATIONALIZATION_NEGOTIATION_MAX_ROUNDS`).

    Same reading rule as :func:`max_commands_per_technique`: unset, empty or invalid
    falls back to :data:`DEFAULT_NEGOTIATION_MAX_ROUNDS`.
    """
    from app.services.ingestion.workdir import read_env_int

    return read_env_int(NEGOTIATION_MAX_ROUNDS_ENV_VAR, DEFAULT_NEGOTIATION_MAX_ROUNDS)


def select_candidates(
    pool: list[dict[str, Any]], platform: str | None, limit: int | None = None
) -> list[dict[str, Any]]:
    """Candidate selector: filter by platform, order by ``command_ref``, cap (design D2).

    Keeps the pool entries whose executor platform equals ``platform`` (any entry
    when ``platform`` is ``None``), orders them by ``command_ref`` ascending
    (entries without a ``command_ref`` go last, keeping their relative order),
    and keeps the first ``limit`` entries. ``limit=None`` reads
    :func:`max_commands_per_technique`; ``0`` disables the cap. Pure and
    deterministic: the same pool gives the same candidates in the same order.
    """
    wanted = (platform or "").strip().lower()
    if wanted:
        kept = [
            entry
            for entry in pool
            if isinstance(entry.get("platform"), str)
            and entry["platform"].strip().lower() == wanted
        ]
    else:
        kept = list(pool)

    def sort_key(entry: dict[str, Any]) -> tuple[int, int]:
        ref = entry.get("command_ref")
        return (0, ref) if isinstance(ref, int) else (1, 0)

    ordered = sorted(kept, key=sort_key)  # stable
    cap = max_commands_per_technique() if limit is None else limit
    if cap <= 0 or len(ordered) <= cap:
        return ordered
    return ordered[:cap]


def ordered_flow_from_payload(payload: dict[str, Any] | None, campaign_id: str) -> FlowView | None:
    """Build a :class:`FlowView` in Dependency_Graph topological order from ``artifacts.flow``.

    Reads the flow content (``structural_nodes`` and ``arestas``), orders the steps
    with :func:`~app.services.ai.dependency_graph.topological_order` (ties broken by
    step id) and returns one node per step. Returns ``None`` when the payload holds
    no steps. Read only: the graph is never written back.
    """
    from app.services.ai.dependency_graph import (
        DependencyGraph,
        GraphEdge,
        GraphNode,
        topological_order,
    )
    from app.services.flow.flow_view import FlowEdgeView, FlowNodeView, FlowView

    content = (payload or {}).get("content") or {}
    raw_nodes = content.get("structural_nodes") or []
    graph_nodes: dict[str, GraphNode] = {}
    for raw in raw_nodes:
        step_id, technique_id = raw.get("node_id"), raw.get("technique_id")
        if (
            isinstance(step_id, str)
            and isinstance(technique_id, str)
            and step_id not in graph_nodes
        ):
            graph_nodes[step_id] = GraphNode(
                step_id=step_id,
                technique_id=technique_id,
                technique_name=raw.get("technique_name"),
                tactic=raw.get("tactic"),
            )
    if not graph_nodes:
        return None

    edges = [
        GraphEdge(source=e["de"], target=e["para"], origin=e.get("origin") or "agent_inferred")
        for e in content.get("arestas") or []
        if e.get("de") in graph_nodes and e.get("para") in graph_nodes
    ]
    graph = DependencyGraph(nodes=list(graph_nodes.values()), edges=edges)
    return FlowView(
        campaign_id=campaign_id,
        name=campaign_id,
        curated=False,
        can_advance=True,
        nodes=[
            FlowNodeView(
                node_id=step_id,
                technique_id=graph_nodes[step_id].technique_id,
                technique_name=graph_nodes[step_id].technique_name,
                tactic=graph_nodes[step_id].tactic,
            )
            for step_id in topological_order(graph)
        ],
        edges=[FlowEdgeView(source=e.source, target=e.target) for e in edges],
    )


class AiOperationalizer:
    """Operationalization phase agent satisfying :class:`OperationalizerByOrigin` structurally.

    Selects and parametrizes concrete commands from the Atomic Red Team command
    pool for each attack flow node, and derives the :class:`EnvironmentParameters`. The
    LLM chooses/adapts the atomic tests (primed by cross-campaign RAG experience);
    the command parser self-checks each proposal, and the project's
    service-inference heuristic is reused to derive the services to provision. It
    stamps ``ai_generated`` on every produced artifact (Req. 2.4, 2.5).

    The agent only PROPOSES: emitted commands remain subject to the unchanged
    downstream containment check (Req. 8.1). This class exposes exactly
    ``origin()`` + ``operationalize()`` with the seam's signatures, so it is
    injectable in place of the curation operationalizer without any downstream
    change (structural duck typing — no explicit inheritance).
    """

    def __init__(
        self,
        *,
        chat: Any = None,
        memory: ExperienceMemory | None = None,
        atomic_lookup: Callable[[str], list[dict]] | None = None,
        parser: Callable[[str], dict] | None = None,
        trace_sink: list[dict] | None = None,
        image_resolver: Any = None,
        technique_set: list[str] | None = None,
        campaign_platform: str | None = None,
        recorder: Any = None,
        emulability: dict[str, tuple[str, str]] | None = None,
        command_store: Callable[[str, str, str], int | None] | None = None,
        target_plan: TargetPlan | None = None,
        intel: dict[str, Any] | None = None,
    ) -> None:
        """Assemble the agent with lazily-injected collaborators.

        Nothing here performs I/O (Req. 1.7): the collaborators are only stored.
        Each one is resolved on first use inside :meth:`operationalize` — the
        tool wrappers from :mod:`app.services.ai.tools`, the LLM factory from
        :mod:`app.services.ai.llm` and the RAG :class:`ExperienceMemory` — so the
        agent can be constructed (and unit-tested with fakes) without a live
        backend.

        Args:
            chat: LangChain chat model used to select/adapt the atomic tests.
                When ``None`` the agent is not primed by the LLM and falls back to
                a deterministic selection of the command pool; it never builds a
                chat model at import time.
            memory: RAG :class:`ExperienceMemory` used to prime the proposal with
                known-good command shapes from *other* campaigns. Optional; when
                ``None`` the agent proposes without RAG priming.
            atomic_lookup: The Atomic Red Team command source — a callable
                ``technique_id -> list[dict]``. Defaults lazily to
                :func:`app.services.ai.tools.tool_atomic_lookup`.
            parser: The containment command parser used for self-checking a
                proposed command's destinations — a callable ``command -> dict``.
                Defaults lazily to :func:`app.services.ai.tools.tool_parse_command`.
            image_resolver: :class:`ImageResolver` used by the negotiation to check
                that an image exists for each technique. `None` skips that check.
            emulability: Verdict per technique id, ``(kind, reason_code)`` with kind
                ``container`` | ``dispensable`` | ``not_container`` (task 15.3).
                ``not_container`` techniques are excluded, ``dispensable`` ones get no
                commands. A technique without a verdict is treated as ``container``.
            command_store: ``(technique_id, executor, command) -> technique_commands.id``,
                called for every command the agent creates and that passes the checks.
            target_plan: The baseline Target_Plan whose role tokens the agent may write.
                Its token spellings are deferred (valid, no address yet). Without a plan
                every ``{{TARGET_..._IP}}`` token is unknown and the command is discarded
                with ``unknown_target_role``.
        """
        self._chat = chat
        self._memory = memory
        self._atomic = atomic_lookup
        self._parser = parser
        # Optional ImageResolver for the negotiation's image check (design D14);
        # without it the check skips the image step.
        self._image_resolver = image_resolver
        # Run selection (state keys ``technique_set`` and ``campaign_platform``).
        # An empty or absent set means "no restriction" (legacy callers).
        self._technique_set = frozenset(technique_set or ())
        self._campaign_platform = campaign_platform
        # Optional PhaseLogRecorder; never required, never raises.
        self._recorder = recorder
        self._emulability = dict(emulability or {})
        self._command_store = command_store
        self._target_plan = target_plan
        # ``IntelFinding`` dump (``artifacts["intel"]``); ``None`` keeps the
        # behavior exactly as before the intel phase existed (Req. 3.1, 3.2).
        self._intel = intel
        self._table_cache: PlaceholderTable | None = None
        # Techniques left out by the emulability verdict, filled by the selection
        # pass: ``{"technique_id", "reason_code"}`` (the Run_Manifest exclusion
        # shape) and ``{"technique_id", "reason_code"}`` for the dispensable ones.
        self.exclusions: list[dict[str, str]] = []
        self.dispensable: list[dict[str, str]] = []
        # Optional Audit_Trace sink injected by the LangGraph ``node`` wrapper,
        # carried as an instance attribute — NOT an ``operationalize`` parameter —
        # so the ``@runtime_checkable`` ``OperationalizerByOrigin`` seam signature
        # (``operationalize(campaign, flow)``) is byte-for-byte unchanged (design
        # §A). When ``None`` no trace is captured and behavior is unchanged.
        self._trace_sink = trace_sink

    # -- Seam API -----------------------------------------------------------

    def origin(self) -> TranslationSource:
        """Stamp ``ai_generated`` on the Operationalization phase output (Req. 2.4, 2.5)."""
        return TranslationSource.AI_GENERATED

    def operationalize(self, campaign: str, flow: FlowView) -> ProducedOperationalization:
        """Produce the two Operationalization phase artifacts for ``campaign`` with ``origin=ai_generated``.

        Walks the Flow phase :class:`FlowView` and, per node, looks up the Atomic Red
        Team command pool for the node's technique, selects/parametrizes the
        commands (LLM-primed by RAG when available, deterministic otherwise), and
        assembles:

        1. the **ordered Abilities** (``OperationalizationOutput`` with ``atomic_ordering``
           and ``translation_source=ai_generated``); ``None`` when the attack flow yields no
           operationalizable technique (Req. 8.1), mirroring the curation seam's
           suppressed output; and
        2. the derived :class:`EnvironmentParameters` (hosts resolved from the
           proposed commands' internal destinations, services inferred by the
           reused heuristic, ``network_context`` notes), with the platform always
           ``CONTAINER``.

        The two artifacts come out in **separate** fields of
        :class:`ProducedOperationalization` (Req. 8.4). Every emitted command is
        still subject to the unchanged downstream containment check — this method
        only proposes (Req. 8.1).

        Audit_Trace capture (Req. 1.2, 1.3, 2.2, 2.3): when the node wrapper
        injected an ``trace_sink`` (a ``list[dict]``) into the constructor, the
        agent appends a single :class:`~app.services.ai.state.AgentTrace` dict
        capturing its LLM call sites — ``agent_input`` carrying the attack flow (the
        prior-phase artifact used as the modeling for this phase), the retrieved
        experience and the (absent) attack context / prior artifacts;
        ``processing`` carrying the per-node ``llm_prompt`` / raw ``llm_response``,
        the ``reasoning``, the ``tools_invoked`` and the (absent) repair fields.
        The sink is an injected instance attribute (NOT an ``operationalize``
        parameter) so the ``@runtime_checkable`` ``OperationalizerByOrigin`` seam
        signature is byte-for-byte unchanged; genuinely-absent elements are
        recorded with an explicit ``None`` sentinel the serialization layer maps to
        "not available".
        """
        experience = self._prime_experience(campaign, flow)

        # Per-node LLM prompt/response capture for the trace (populated by the
        # selection pass when an LLM is injected; stays empty on the deterministic
        # fallback so the trace honestly records "no LLM call").
        llm_calls: list[dict[str, Any]] = []
        selection_log: list[dict[str, Any]] = []
        selections = self._select_per_node(
            campaign, flow, experience, llm_calls=llm_calls, selection_log=selection_log
        )

        # Guard the Dependency_Graph (Req. 5.6): Step_Arguments for a step id that
        # is not a graph node are rejected and recorded. The graph itself (``flow``)
        # is only read in this phase and never written back (Req. 5.7).
        selections = self._reject_unknown_steps(flow, selections, selection_log)

        environment_requirements, negotiation = self._negotiate(campaign, selections)
        abilities = self._build_abilities(selections)
        parameters = self._derive_parameters(campaign, selections)

        if self._trace_sink is not None:
            tools_invoked = ["tool_atomic_lookup", "tool_parse_command"]
            if self._memory is not None:
                tools_invoked.insert(0, "experience_memory.retrieve")
            self._trace_sink.append(
                {
                    "phase": AgentPhase.OPERATIONALIZATION.value,
                    "iteration": None,
                    "agent_input": {
                        "modeling": self._flow_summary(flow),
                        "retrieved_experience": experience,
                        "attack_context": None,
                        "prior_artifacts": {"flow": self._flow_summary(flow)},
                    },
                    "processing": {
                        "llm_prompt": [call["prompt"] for call in llm_calls] if llm_calls else None,
                        "llm_response": [call["response"] for call in llm_calls]
                        if llm_calls
                        else None,
                        "reasoning": None,
                        "tools_invoked": tools_invoked,
                        "repair_attempts": 0,
                        "repair_hints": None,
                        "command_selection": selection_log or None,
                        "negotiation": negotiation.model_dump(mode="json")
                        if negotiation.rounds
                        else None,
                    },
                }
            )

        return ProducedOperationalization(
            campaign_id=campaign,
            abilities=abilities,
            parameters=parameters,
            environment_requirements=environment_requirements,
            negotiation=negotiation,
            origin=self.origin(),
        )

    def _reject_unknown_steps(
        self,
        flow: FlowView,
        selections: list[dict[str, Any]],
        selection_log: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Drop Step_Arguments whose step id is not a node of the Dependency_Graph.

        Read only on ``flow``: the graph is never modified (Req. 5.6, 5.7). Each
        rejected id is recorded in ``selection_log`` and in the Phase_Log.
        """
        graph_step_ids = {getattr(n, "node_id", None) for n in getattr(flow, "nodes", []) or []}
        accepted: list[dict[str, Any]] = []
        for selection in selections:
            step_id = selection.get("node_id")
            if step_id in graph_step_ids:
                accepted.append(selection)
                continue
            selection_log.append({"node_id": step_id, "event": "rejected_unknown_step"})
            if self._recorder is not None:
                self._recorder.validation(
                    str(step_id), "unknown_step_id", {"technique_id": selection.get("technique_id")}
                )
        return accepted

    @staticmethod
    def _flow_summary(flow: FlowView) -> dict[str, Any]:
        """A compact, JSON-native summary of the attack flow for the trace ``agent_input``."""
        nodes = []
        for node in getattr(flow, "nodes", []) or []:
            nodes.append(
                {
                    "node_id": getattr(node, "node_id", None),
                    "technique_id": getattr(node, "technique_id", None),
                    "technique_name": getattr(node, "technique_name", None),
                    "tactic": getattr(node, "tactic", None),
                }
            )
        return {
            "campaign_id": getattr(flow, "campaign_id", None),
            "name": getattr(flow, "name", None),
            "nodes": nodes,
        }

    def _placeholder_table(self) -> PlaceholderTable:
        """Attacker tokens with addresses plus the plan role tokens as deferred (cached)."""
        if self._table_cache is None:
            from app.services.ai.address_placeholders import build_placeholder_table

            self._table_cache = build_placeholder_table(self._target_plan)
        return self._table_cache

    # -- Collaborators resolved lazily --------------------------------------

    def _atomic_lookup(self) -> Callable[[str], list[dict]]:
        """Resolve the Atomic Red Team command source, defaulting lazily."""
        if self._atomic is not None:
            return self._atomic
        from app.services.ai.tools import tool_atomic_lookup

        return tool_atomic_lookup

    def _parse_command(self) -> Callable[[str], dict]:
        """Resolve the containment self-check parser, defaulting lazily."""
        if self._parser is not None:
            return self._parser
        from app.services.ai.tools import tool_parse_command

        return tool_parse_command

    def _prime_experience(self, campaign: str, flow: FlowView) -> list[dict[str, Any]]:
        """Retrieve cross-campaign RAG experience to prime the proposal (Req. 2.2).

        Uses the injected :class:`ExperienceMemory` to fetch known-good command
        shapes from *other* campaigns. The memory already degrades to an empty set
        when unreachable, so a missing/failing memory simply yields no priming and
        the agent proposes without it.
        """
        if self._memory is None:
            return []
        query = self._experience_query(flow)
        try:
            return self._memory.retrieve(campaign_id=campaign, query=query)
        except Exception:  # noqa: BLE001 -- priming is best-effort (Req. 5.7)
            return []

    @staticmethod
    def _experience_query(flow: FlowView) -> str:
        """Build the RAG query text from the attack flow's techniques (traceable, compact)."""
        parts: list[str] = [getattr(flow, "name", "") or getattr(flow, "campaign_id", "")]
        for node in getattr(flow, "nodes", []) or []:
            technique_id = getattr(node, "technique_id", None)
            technique_name = getattr(node, "technique_name", None)
            if technique_id or technique_name:
                parts.append(f"{technique_id or ''} {technique_name or ''}".strip())
        return "\n".join(part for part in parts if part)

    # -- Per-node command selection/parametrization -------------------------

    def _select_per_node(
        self,
        campaign: str,
        flow: FlowView,
        experience: list[dict[str, Any]],
        *,
        llm_calls: list[dict[str, Any]] | None = None,
        selection_log: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Select/parametrize one Ability worth of commands per attack flow node (Req. 2.2).

        For each node carrying a technique, fetches the Atomic Red Team command
        pool and picks the concrete commands to propose. When an LLM is injected
        it is asked to choose/adapt the atomic tests (primed by ``experience``);
        otherwise the agent falls back to a deterministic selection of the pool so
        it stays usable without a live endpoint. Each chosen command is
        self-checked with the containment parser (purely to avoid proposing what
        the downstream gate would reject — the gate stays authoritative, Req. 8.1).

        Returns one selection dict per operationalizable node, in attack flow order::

            {
                "node_id": str,
                "ability_id": str,
                "technique_id": str | None,
                "technique_name": str | None,
                "tactic": str | None,
                "commands": [{"name", "platform", "command"}...],
            }
        """
        lookup = self._atomic_lookup()
        selections: list[dict[str, Any]] = []
        facts = self._campaign_facts(campaign, flow)
        nodes_by_id = {getattr(n, "node_id", None): n for n in getattr(flow, "nodes", []) or []}
        dependencies_by_step: dict[Any, list[Any]] = {}
        for edge in getattr(flow, "edges", []) or []:
            source = nodes_by_id.get(getattr(edge, "source", None))
            if source is not None:
                dependencies_by_step.setdefault(getattr(edge, "target", None), []).append(source)

        for node in getattr(flow, "nodes", []) or []:
            technique_id = getattr(node, "technique_id", None)
            if not technique_id:
                # No technique to operationalize for this node (Req. 8.1).
                continue
            if self._technique_set and technique_id not in self._technique_set:
                # Outside the Technique_Set: never operationalized (Req. 4.5).
                continue

            node_key = getattr(node, "node_id", None) or technique_id
            if self._skip_by_emulability(node_key, technique_id, selection_log):
                continue

            # Atomic candidates are references. The Linux ones come first; when none
            # exists the references of other platforms are still shown (with their
            # platform) so the agent can adapt them or create its own command.
            raw_pool = lookup(technique_id) or []
            pool = select_candidates(raw_pool, self._campaign_platform) or select_candidates(
                raw_pool, None
            )
            chosen = self._choose_commands(
                node,
                pool,
                experience,
                llm_calls=llm_calls,
                facts=facts,
                selection_log=selection_log,
                dependencies=dependencies_by_step.get(getattr(node, "node_id", None), []),
            )
            if not chosen:
                # No command survived the LLM call (after repair) nor the
                # deterministic fallback: this step alone is unresolved (Req.
                # 6.6, 6.7, 9.5). The other steps' Step_Arguments are untouched —
                # this loop iteration simply contributes nothing for this node.
                if selection_log is not None:
                    selection_log.append({"node_id": node_key, "event": "unresolved"})
                if self._recorder is not None:
                    self._recorder.validation(
                        node_key, "unresolved", {"technique_id": technique_id}
                    )
                continue

            # Self-check each proposed command (best-effort; the downstream
            # containment gate remains the authoritative check — Req. 8.1).
            self._self_check(chosen)

            selections.append(
                {
                    "node_id": getattr(node, "node_id", None) or (technique_id or "node"),
                    "ability_id": self._ability_id_for(node, pool, len(selections)),
                    "technique_id": technique_id,
                    "technique_name": getattr(node, "technique_name", None)
                    or self._first_nonempty(pool, "technique_name"),
                    "tactic": getattr(node, "tactic", None) or self._first_nonempty(pool, "tactic"),
                    "commands": chosen,
                }
            )

        return selections

    def _skip_by_emulability(
        self,
        node_key: str,
        technique_id: str,
        selection_log: list[dict[str, Any]] | None,
    ) -> bool:
        """Record and skip a technique the target cannot emulate or that needs no command.

        ``not_container`` techniques are excluded (reason ``not_container:<code>``, the
        Run_Manifest exclusion shape); ``dispensable`` ones stay in the flow but get no
        commands and no LLM call. Returns ``True`` when the step must be skipped.
        """
        verdict = self._emulability.get(technique_id)
        if verdict is None:
            return False
        kind, reason = verdict
        if kind == "not_container":
            reason_code = f"not_container:{reason}"
            target, event = self.exclusions, "excluded"
        elif kind == "dispensable":
            reason_code = f"dispensable:{reason}"
            target, event = self.dispensable, "dispensable"
        else:
            return False
        entry = {"technique_id": technique_id, "reason_code": reason_code}
        if entry not in target:
            target.append(entry)
        if selection_log is not None:
            selection_log.append({"node_id": node_key, "event": event, **entry})
        if self._recorder is not None:
            self._recorder.validation(node_key, event, dict(entry))
        return True

    def _choose_commands(
        self,
        node: Any,
        pool: list[dict[str, Any]],
        experience: list[dict[str, Any]],
        *,
        llm_calls: list[dict[str, Any]] | None = None,
        facts: str | None = None,
        selection_log: list[dict[str, Any]] | None = None,
        dependencies: list[Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Pick the concrete commands to propose for ``node`` from its ``pool``.

        With an LLM injected, delegates the selection/adaptation to it; on any LLM
        error (or when no LLM is injected) falls back to the deterministic default
        so the agent never hard-fails on priming alone. The returned commands are
        normalized to ``{"name", "platform", "command"}`` entries. When
        ``llm_calls`` is supplied the LLM prompt/response for this node is recorded
        into it for the Audit_Trace.
        """
        node_key = getattr(node, "node_id", None) or getattr(node, "technique_id", None)
        if self._chat is not None:
            try:
                chosen = self._choose_with_llm(
                    node,
                    pool,
                    experience,
                    llm_calls=llm_calls,
                    facts=facts,
                    selection_log=selection_log,
                    dependencies=dependencies,
                )
                if chosen:
                    return chosen
                if selection_log is not None:
                    selection_log.append(
                        {
                            "node_id": node_key,
                            "event": "fallback",
                            "reason": "no_item_accepted",
                        }
                    )
            except Exception as exc:  # noqa: BLE001 -- degrade to deterministic selection
                if selection_log is not None:
                    selection_log.append(
                        {
                            "node_id": node_key,
                            "event": "fallback",
                            "reason": f"llm_error:{type(exc).__name__}",
                        }
                    )
        elif selection_log is not None:
            selection_log.append(
                {"node_id": node_key, "event": "fallback", "reason": "no_chat_model"}
            )
        return self._default_selection(pool, selection_log=selection_log, node_id=node_key)

    def _choose_with_llm(
        self,
        node: Any,
        pool: list[dict[str, Any]],
        experience: list[dict[str, Any]],
        *,
        llm_calls: list[dict[str, Any]] | None = None,
        facts: str | None = None,
        selection_log: list[dict[str, Any]] | None = None,
        dependencies: list[Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Ask the injected LLM for the arguments of the candidates of ``node`` (one call per step).

        The prompt shows the step, its dependencies and its candidates, with lab
        addresses masked as placeholders. The model returns a JSON array of
        ``{"candidate": <1-based index>, "arguments": {name: value}}``; code builds
        each command from the candidate template and the values. A reply that does
        not map onto the candidates yields an empty selection, letting the caller
        fall back deterministically.
        """
        import json

        node_key = getattr(node, "node_id", None) or getattr(node, "technique_id", None)
        table = self._placeholder_table()
        # Only entries that carry a command are shown, numbered from 1 in the
        # prompt, so the model's "candidate" index maps onto this list.
        shown = [entry for entry in pool if (entry.get("command") or "").strip()]

        prompt = self._build_prompt(
            node, shown, experience, facts, dependencies=dependencies, table=table
        )
        reply = self._chat.invoke(prompt)
        text = getattr(reply, "content", reply)
        if not isinstance(text, str):
            text = str(text)

        if llm_calls is not None:
            llm_calls.append({"node_id": node_key, "prompt": prompt, "response": text})
        if self._recorder is not None:
            self._recorder.llm_call(node_key, prompt, text)

        def discard(reason: str, item: Any = None) -> None:
            if selection_log is not None:
                selection_log.append(
                    {
                        "node_id": node_key,
                        "event": "discarded",
                        "reason": reason,
                        "item": item if isinstance(item, (str, dict)) else None,
                    }
                )
            if self._recorder is not None:
                self._recorder.validation(
                    node_key, reason, {"item": item if isinstance(item, (str, dict)) else None}
                )

        try:
            proposed = json.loads(text)
        except (ValueError, TypeError):
            discard("response_not_json")
            return []
        if not isinstance(proposed, list):
            discard("response_not_a_list")
            return []

        technique_id = getattr(node, "technique_id", None)
        chosen: list[dict[str, Any]] = []
        failed_creates: list[tuple[dict[str, Any], str]] = []

        def process(items: list[Any], *, allow_candidates: bool) -> None:
            for item in items:
                if not isinstance(item, dict):
                    discard("item_has_unsupported_shape", None)
                    continue
                if "create" in item:
                    created, reason = self._accept_created(
                        node_key, technique_id, item.get("create"), table
                    )
                    if created is not None:
                        chosen.append(created)
                    else:
                        discard(reason or "create_rejected", item)
                        failed_creates.append((item, reason or "create_rejected"))
                    continue
                if not allow_candidates:
                    discard("repair_reply_has_no_create", item)
                    continue
                index = item.get("candidate")
                if (
                    isinstance(index, bool)
                    or not isinstance(index, int)
                    or not 1 <= index <= len(shown)
                ):
                    discard("candidate_out_of_range", item)
                    continue
                arguments = item.get("arguments")
                if arguments is None:
                    arguments = {}
                if not isinstance(arguments, dict):
                    discard("arguments_not_an_object", item)
                    continue
                entry = shown[index - 1]
                normalized = self._normalize_command(entry)
                before = normalized["template"]
                built = self._build_final(
                    normalized["template"], arguments, entry.get("input_arguments"), table
                )
                if not built.command.strip():
                    discard("command_is_empty_or_not_text", item)
                    continue
                after = built.command.strip()
                if self._recorder is not None:
                    table_used = sorted(
                        {p.name for p in built.parameters if p.origin == "placeholder_table"}
                    )
                    self._recorder.replacement(node_key, before, after, table_used)
                check = self._check_built_command(after, entry.get("name"))
                if check is not None:
                    discard(check, item)
                    continue
                normalized["command"] = after
                normalized["parameters"] = [
                    {"name": p.name, "value": p.value, "source": p.origin} for p in built.parameters
                ]
                chosen.append(normalized)

        process(proposed, allow_candidates=True)

        # One repair pass, only when a created command failed a check: the model is
        # told why and may answer with corrected ``create`` objects.
        if failed_creates:
            repaired = self._repair_created(
                prompt, text, failed_creates, node_key, llm_calls, selection_log
            )
            failed_creates.clear()
            if repaired:
                process(repaired, allow_candidates=False)

        if chosen and selection_log is not None:
            selection_log.append(
                {
                    "node_id": node_key,
                    "event": "accepted",
                    "arguments_source": "agent",
                    "accepted": len(chosen),
                    "sources": [command.get("source") for command in chosen],
                }
            )
        for command in chosen:
            if self._recorder is not None:
                self._recorder.validation(
                    node_key,
                    "command_accepted",
                    {
                        "source": command.get("source"),
                        "command_ref": command.get("command_ref"),
                        "executor": command.get("name"),
                    },
                )
        return chosen

    def _repair_created(
        self,
        prompt: str,
        previous_reply: str,
        failed: list[tuple[dict[str, Any], str]],
        node_key: str | None,
        llm_calls: list[dict[str, Any]] | None,
        selection_log: list[dict[str, Any]] | None,
    ) -> list[Any]:
        """Ask the model once to correct the created commands that failed a check.

        Returns the parsed JSON array of the reply, or ``[]`` when the reply is not one.
        """
        import json

        reasons = "\n".join(f"- {reason}" for _, reason in failed)
        repair_prompt = (
            f"{prompt}\n\nYour previous reply was:\n{previous_reply}\n\n"
            "These commands you created were rejected:\n"
            f"{reasons}\n"
            "Return a JSON array with corrected objects "
            '{"create": {"executor": "sh|bash", "command": "...", "arguments": {...}}} '
            "only. The command must run on Linux, use only the {{...}} address placeholders "
            "for lab addresses and leave no #{name} placeholder without an argument value."
        )
        if selection_log is not None:
            selection_log.append({"node_id": node_key, "event": "repair_attempt"})
        reply = self._chat.invoke(repair_prompt)
        text = getattr(reply, "content", reply)
        if not isinstance(text, str):
            text = str(text)
        if llm_calls is not None:
            llm_calls.append({"node_id": node_key, "prompt": repair_prompt, "response": text})
        if self._recorder is not None:
            self._recorder.llm_call(node_key, repair_prompt, text, kind="repair")
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            return []
        return parsed if isinstance(parsed, list) else []

    def _accept_created(
        self,
        node_key: str | None,
        technique_id: str | None,
        create: Any,
        table: Any,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Validate and store a command the agent created for one step.

        Runs the same checks as a built candidate (Linux executor and path style,
        foreign addresses, leftover tokens) after resolving the address placeholders.
        Returns ``(command, None)`` on success and ``(None, reason_code)`` on failure.
        """
        from app.services.ai.address_placeholders import resolve_address_placeholders
        from app.services.environment.target_plan import TARGET_TOKEN_RE

        if not isinstance(create, dict):
            return None, "create_not_an_object"
        executor = create.get("executor")
        command_text = create.get("command")
        if not isinstance(executor, str) or executor.strip().lower() not in _CREATE_EXECUTORS:
            return None, "create_executor_invalid"
        if not isinstance(command_text, str) or not command_text.strip():
            return None, "command_is_empty_or_not_text"
        arguments = create.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return None, "arguments_not_an_object"
        if not isinstance(technique_id, str) or not technique_id:
            return None, "create_without_technique"

        executor = executor.strip().lower()
        template = command_text.strip()
        built = self._build_final(template, arguments, None, table)
        after = built.command.strip()
        if not after:
            return None, "command_is_empty_or_not_text"
        if self._recorder is not None:
            table_used = sorted(
                {p.name for p in built.parameters if p.origin == "placeholder_table"}
            )
            self._recorder.replacement(node_key, template, after, table_used)
        unknown_tokens = resolve_address_placeholders(after, table).unknown_tokens
        if any(TARGET_TOKEN_RE.fullmatch(token) for token in unknown_tokens):
            return None, "unknown_target_role"
        if unknown_tokens:
            return None, "unknown_address_placeholder"
        check = self._check_built_command(after, executor, require_linux=True)
        if check is not None:
            return None, check

        command_ref = None
        if self._command_store is not None:
            command_ref = self._command_store(technique_id, executor, template)
        return {
            "name": executor,
            "platform": _CREATED_PLATFORM,
            "command": after,
            "template": template,
            "command_ref": command_ref,
            "source": _CREATED_SOURCE,
            "parameters": [
                {"name": p.name, "value": p.value, "source": p.origin} for p in built.parameters
            ],
        }, None

    @staticmethod
    def _build_final(
        template: str,
        arguments: dict[str, Any] | None,
        input_arguments: Any,
        table: Any,
    ) -> Any:
        """Build the final command: address placeholders of the template, then the arguments.

        :func:`build_command` only resolves ``{{...}}`` inside argument values, so a
        template that carries an address placeholder itself (the commands the agent
        created) is resolved here first.
        """
        from app.services.ai.address_placeholders import resolve_address_placeholders
        from app.services.atomic_arguments import build_command

        resolved = resolve_address_placeholders(template, table).text
        return build_command(resolved, arguments, input_arguments, table)

    @staticmethod
    def _build_prompt(
        node: Any,
        pool: list[dict[str, Any]],
        experience: list[dict[str, Any]],
        facts: str | None = None,
        dependencies: list[Any] | None = None,
        table: Any = None,
    ) -> str:
        """Render the per-step prompt: the step, its dependencies and its candidates.

        Candidates are Command_Templates with their arguments; the Atomic
        defaults are presented as suggestions only (Req. 12.2, 12.5, 12.6). Lab
        addresses are replaced by Address_Placeholders in the whole prompt, so the
        model never sees a concrete lab IP (Req. 8.1).
        """
        from app.services.ai.address_placeholders import (
            build_placeholder_table,
            mask_addresses,
        )
        from app.services.ai.command_context import (
            build_agent_command_context,
            render_candidates,
        )

        technique_id = getattr(node, "technique_id", None)
        technique_name = getattr(node, "technique_name", None)
        tactic = getattr(node, "tactic", None)
        candidates = render_candidates(build_agent_command_context(pool))
        hints = [hit.get("content") for hit in experience if hit.get("content")]
        dependency_lines = [
            f"- {getattr(dep, 'technique_id', None) or '?'} "
            f"{getattr(dep, 'technique_name', None) or ''}".rstrip()
            for dep in dependencies or []
        ]
        prompt = (
            "You operationalize ONE step of an attack flow: you choose or create "
            "the command that emulates the technique.\n"
            f"Step: {technique_id} {technique_name or ''} (tactic: {tactic or 'unknown'})\n"
            "Steps that run before this one:\n"
            + ("\n".join(dependency_lines) if dependency_lines else "- none")
            + "\nThe target is a Linux container. Every command must run there "
            "(sh or bash, POSIX paths, no PowerShell, no Windows paths).\n"
            "The candidates below are REFERENCES from the Atomic Red Team base, not "
            "the truth. Each one is a command TEMPLATE with placeholders such as "
            "#{name}, and its platform is shown. A candidate for another platform "
            "does not fit this target. The default values of the arguments are only "
            "suggestions (Windows paths, example IPs) and may not exist in this "
            "campaign's environment.\n"
            "To use a candidate, give the value of every placeholder for THIS "
            "campaign. If no candidate fits Linux, CREATE the command yourself.\n"
            "Write lab addresses only as the {{...}} address placeholders shown "
            "below, never as raw IPs. "
            "PathToAtomicsFolder (or $PathToAtomicsFolder) is the folder where the "
            "payload files live in the campaign container; give a real path for it "
            "as well.\n"
            + (f"Campaign environment facts:\n{facts}\n" if facts else "")
            + "Candidates:\n"
            + (candidates or "none")
            + "\nKnown-good shapes from past campaigns:\n"
            + "\n".join(f"- {hint}" for hint in hints)
            + '\nReturn a JSON array. Each item is either {"candidate": <candidate '
            'number>, "arguments": {<argument name>: <value>}} (do not write the '
            'command itself) or {"create": {"executor": "sh" or "bash", '
            '"command": "<command>", "arguments": {<argument name>: <value>}}} '
            "for a command you create (arguments are optional and fill #{name} "
            "placeholders of your command). Return the JSON array only."
        )
        return mask_addresses(prompt, table if table is not None else build_placeholder_table())

    def _campaign_facts(self, campaign: str, flow: FlowView) -> str:
        """Environment facts really available at operationalization time."""
        from app.services.ai.command_context import render_campaign_facts
        from app.services.environment.operationalizer import render_intel_facts

        facts = render_campaign_facts(
            campaign,
            getattr(flow, "name", None),
            # A step prompt names only its own step and its dependencies
            # (Req. 6.4), so the other flow nodes are not listed here.
            [],
            plan=self._target_plan,
        )
        intel_facts = render_intel_facts(self._intel)
        if not intel_facts:
            return facts
        return f"{facts}\n{intel_facts}" if facts else intel_facts

    def _default_selection(
        self,
        pool: list[dict[str, Any]],
        *,
        selection_log: list[dict[str, Any]] | None = None,
        node_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Deterministic fallback: first command per platform, defaults applied.

        Keeps the selection small and stable (one command per executor platform,
        in pool order). Each template is built with :func:`build_command` on the
        OUTPUT side only (never in the agent context), resolving Address_Placeholders
        against the lab table so Atomic Red Team example suggestions never leak a
        foreign address; the source is recorded in ``selection_log`` as
        ``atomic_defaults`` together with the arguments that stayed unresolved
        (Req. 12.9). Every built command goes through the same platform, foreign
        address and leftover-token checks as the LLM path (Req. 7.3, 9.2, 9.5,
        10.5); a discarded command is logged and dropped rather than proposed, and
        a technique left with no surviving command is reported as unresolved.
        """
        picked: list[dict[str, Any]] = []
        seen_platforms: set[str | None] = set()
        for entry in pool:
            command = (entry.get("command") or "").strip()
            if not command:
                continue
            platform = entry.get("platform")
            if platform in seen_platforms:
                continue
            seen_platforms.add(platform)
            picked.append(entry)
        if not picked and pool:
            # Every entry shared a platform with no command; fall back to the
            # first entry that carries a command.
            for entry in pool:
                if (entry.get("command") or "").strip():
                    picked.append(entry)
                    break

        table = self._placeholder_table()
        chosen: list[dict[str, Any]] = []
        for entry in picked:
            normalized = self._normalize_command(entry)
            before = normalized["command"]
            built = self._build_final(
                normalized["template"], None, entry.get("input_arguments"), table
            )
            after = built.command.strip()
            if self._recorder is not None:
                table_used = sorted(
                    {p.name for p in built.parameters if p.origin == "placeholder_table"}
                )
                self._recorder.replacement(node_id, before, after, table_used)
            check = self._check_built_command(after, entry.get("name"))
            if check is not None:
                if selection_log is not None:
                    selection_log.append(
                        {
                            "node_id": node_id,
                            "event": "discarded",
                            "reason": check,
                            "arguments_source": "atomic_defaults",
                            "command_ref": normalized["command_ref"],
                        }
                    )
                if self._recorder is not None:
                    self._recorder.validation(
                        node_id, check, {"command_ref": normalized["command_ref"]}
                    )
                continue
            normalized["command"] = after
            normalized["parameters"] = [
                {"name": p.name, "value": p.value, "source": p.origin} for p in built.parameters
            ]
            chosen.append(normalized)
            if self._recorder is not None:
                self._recorder.validation(
                    node_id,
                    "command_accepted",
                    {
                        "source": normalized.get("source"),
                        "command_ref": normalized.get("command_ref"),
                        "executor": normalized.get("name"),
                    },
                )
            if selection_log is not None:
                selection_log.append(
                    {
                        "node_id": node_id,
                        "event": "selected",
                        "source": normalized.get("source"),
                        "arguments_source": "atomic_defaults",
                        "command_ref": normalized["command_ref"],
                        "unresolved_arguments": list(built.unresolved),
                    }
                )
        return chosen

    @staticmethod
    def _annotate_parameters(command: dict[str, Any], input_arguments: Any) -> list[dict[str, Any]]:
        """Annotate each parameter of ``command`` with its final value and Parameter_Source.

        The value is read back from the final command by matching it against the
        original template. A parameter whose placeholder is still present has no
        value and is ``unresolved``; one equal to the Atomic default is
        ``atomic_default`` (no agent decision); any other value is
        ``agent_inferred`` (Req. 20.3).
        """
        from app.services.atomic_arguments import (
            PATH_ARGUMENT_NAME,
            detect_argument_names,
            extract_argument_values,
        )

        template = command.get("template") or ""
        final = command.get("command") or ""
        values = extract_argument_values(template, final)
        specs = input_arguments if isinstance(input_arguments, dict) else {}
        parameters: list[dict[str, Any]] = []
        for name in detect_argument_names(template):
            value = values.get(name)
            leftover = (
                value in (PATH_ARGUMENT_NAME, f"${PATH_ARGUMENT_NAME}")
                if name == PATH_ARGUMENT_NAME
                else value == f"#{{{name}}}"
            )
            if value is None or leftover:
                source, value = "unresolved", None
            else:
                spec = specs.get(name)
                default = spec.get("default") if isinstance(spec, dict) else None
                is_default = default is not None and value == str(default)
                source = "atomic_default" if is_default else "agent_inferred"
            parameters.append({"name": name, "value": value, "source": source})
        return parameters

    def _check_built_command(
        self, command: str, executor: str | None, *, require_linux: bool = False
    ) -> str | None:
        """Run the platform, foreign-address and leftover-token checks on ``command``.

        Returns the discard reason code of the first failing check, or ``None``
        when ``command`` passes all of them. Used on both the LLM path and the
        deterministic fallback (Req. 7.3, 9.2, 9.5, 10.5).
        """
        from app.services.ai.command_checks import (
            executor_matches_platform,
            find_foreign_addresses,
        )
        from app.services.environment.lab_topology import ATTACKER_STATIC_IPS
        from app.services.environment.target_plan import TARGET_TOKEN_RE

        if _has_leftover_tokens(command):
            return "command_has_unresolved_placeholders"
        deferred = self._placeholder_table().deferred
        if any(token not in deferred for token in TARGET_TOKEN_RE.findall(command)):
            return "unknown_target_role"
        platform = "linux" if require_linux else self._campaign_platform
        if platform and not executor_matches_platform(executor, command, platform):
            return "platform_mismatch"
        # Role tokens are neutral: their addresses do not exist yet (the URL host regex would
        # otherwise read ``http://{{TARGET_WEB_IP}}/`` as a foreign host name).
        neutral = {token.lower() for token in deferred}
        if [
            address
            for address in find_foreign_addresses(command, ATTACKER_STATIC_IPS)
            if address not in neutral
        ]:
            return "foreign_address"
        return None

    @staticmethod
    def _normalize_command(entry: dict[str, Any]) -> dict[str, Any]:
        """Project an atomic-pool entry into the proposed-command shape.

        ``template`` keeps the stored Command_Template and ``command_ref`` the id
        of its ``technique_commands`` row (``None`` for similarity hits).
        """
        command_ref = entry.get("command_ref")
        template = (entry.get("command") or "").strip()
        source = entry.get("source")
        return {
            "name": entry.get("name"),
            "platform": entry.get("platform"),
            "command": template,
            "template": template,
            "command_ref": command_ref if isinstance(command_ref, int) else None,
            "source": source if isinstance(source, str) and source else None,
        }

    def _self_check(self, commands: list[dict[str, Any]]) -> None:
        """Self-check each proposed command through the containment parser.

        Annotates each command with the parser's verdict (destinations and their
        internal/external classification) so the proposal carries the same signal
        the downstream gate uses. This never blocks or executes anything — the
        unchanged containment gate remains the authoritative check (Req. 8.1); a
        parser error is tolerated so self-checking cannot break a proposal.
        """
        parse = self._parse_command()
        for command in commands:
            text = command.get("command") or ""
            try:
                command["parsed"] = parse(text)
            except Exception:  # noqa: BLE001 -- self-check is advisory only
                command["parsed"] = None

    @staticmethod
    def _ability_id_for(node: Any, pool: list[dict[str, Any]], index: int) -> str:
        """Pick a stable ability id for a node's proposed Ability.

        Prefers the pool's source ability id (the Atomic Red Team source the
        commands came from); falls back to a deterministic id built from the
        node/technique so the ordering stays reproducible.
        """
        from app.services.ai.tools import caldera_ability_id

        for entry in pool:
            ability_id = entry.get("ability_id")
            if ability_id:
                return caldera_ability_id(str(ability_id))
        node_id = getattr(node, "node_id", None)
        technique_id = getattr(node, "technique_id", None)
        return caldera_ability_id(str(node_id or technique_id or f"ability-{index}"))

    @staticmethod
    def _first_nonempty(pool: list[dict[str, Any]], key: str) -> str | None:
        """Return the first non-empty ``key`` value across the command pool."""
        for entry in pool:
            value = entry.get(key)
            if value:
                return value
        return None

    # -- Artifact assembly --------------------------------------------------

    def _build_abilities(self, selections: list[dict[str, Any]]) -> OperationalizationOutput | None:
        """Assemble the ordered Abilities (1st artifact) from the selections.

        Mirrors the curation ``OperationalizationOutput`` shape — one
        ``OperationalizationAbilityView`` per operationalized node (its executors are the
        proposed commands), the ``atomic_ordering`` following attack flow order, and
        ``translation_source=ai_generated``. Returns ``None`` when nothing was
        operationalizable (suppressed output — Req. 8.1).
        """
        if not selections:
            return None

        # Imported lazily so importing this module stays light.
        from app.services.emulation.views import (
            CommandParameterView,
            OperationalizationAbilityView,
            OperationalizationAdversaryView,
            OperationalizationExecutorView,
            OperationalizationOutput,
        )

        ability_views: list[OperationalizationAbilityView] = []
        ordering: list[str] = []
        for selection in selections:
            ability_id = selection["ability_id"]
            ordering.append(ability_id)
            ability_views.append(
                OperationalizationAbilityView(
                    ability_id=ability_id,
                    node_id=selection.get("node_id"),
                    name=selection.get("technique_name"),
                    technique_id=selection.get("technique_id"),
                    technique_name=selection.get("technique_name"),
                    tactic=selection.get("tactic"),
                    description=None,
                    executors=[
                        OperationalizationExecutorView(
                            name=command.get("name"),
                            platform=command.get("platform"),
                            command=command.get("command"),
                            command_ref=command.get("command_ref"),
                            source=command.get("source"),
                            template=command.get("template"),
                            parameters=[
                                CommandParameterView(**parameter)
                                for parameter in command.get("parameters") or []
                            ],
                        )
                        for command in selection["commands"]
                    ],
                    translation_source=TranslationSource.AI_GENERATED,
                )
            )

        adversary_view = OperationalizationAdversaryView(
            id=f"adversary-{selections[0]['node_id']}",
            name="AI-generated adversary",
            description=(
                "Grouping of Abilities proposed by the AI agent from the "
                "attack flow (origin ai_generated)."
            ),
            atomic_ordering=list(ordering),
            translation_source=TranslationSource.AI_GENERATED,
        )

        return OperationalizationOutput(
            abilities=ability_views,
            ordering=ordering,
            adversary=adversary_view,
            translation_source=TranslationSource.AI_GENERATED,
            human_curation=False,
            has_abilities=True,
            has_adversary=True,
        )

    def _derive_parameters(
        self, campaign: str, selections: list[dict[str, Any]]
    ) -> EnvironmentParameters:
        """Derive the :class:`EnvironmentParameters` (2nd artifact) from the proposal.

        Resolves target hosts from the proposed commands' **internal** destinations
        (via the containment parser + ``container_for_ip``), infers the services to
        provision by **reusing** the project's service-inference heuristic
        (:func:`app.services.environment.operationalizer._infer_services`), and
        collects no network notes (the attack flow view carries only the technique
        identity, not the curated per-node ``network_context``). The platform is
        always ``CONTAINER`` and the origin ``ai_generated`` (Req. 2.4, 2.5, 17.1).
        """
        # Lazy imports (Req. 1.7): no containment/DTO deps at module import.
        from app.services.containment import (
            container_for_ip,
            is_internal_ip,
            parse_command,
        )
        from app.services.environment.operationalization import (
            EnvironmentParameters,
            EnvironmentPlatform,
            RequiredService,
            TargetHost,
        )
        from app.services.environment.operationalizer import _infer_services

        hosts: list[TargetHost] = []
        hosts_by_key: dict[str, TargetHost] = {}
        services: list[RequiredService] = []
        seen_services: set[tuple[str, str | None]] = set()

        for selection in selections:
            technique_id = selection.get("technique_id")
            commands = [command.get("command") or "" for command in selection["commands"]]

            # Target hosts from the internal destinations of the proposed commands.
            for command_text in commands:
                if not command_text:
                    continue
                for dest in parse_command(command_text).destinations:
                    if not is_internal_ip(dest.value):
                        continue
                    key = dest.value
                    if key in hosts_by_key:
                        continue
                    host = TargetHost(
                        label=f"host_{chr(ord('a') + len(hosts))}"
                        if len(hosts) < 26
                        else f"host_{len(hosts)}",
                        address=dest.value,
                        container=container_for_ip(dest.value),
                    )
                    hosts.append(host)
                    hosts_by_key[key] = host

            # Services inferred from the proposed commands (reused heuristic).
            for service in _infer_services(commands, technique_id, self._intel):
                key_s = (service.description, service.origin_technique)
                if key_s not in seen_services:
                    services.append(service)
                    seen_services.add(key_s)

        return EnvironmentParameters(
            campaign_id=campaign,
            platform=EnvironmentPlatform.CONTAINER,
            hosts=hosts,
            services=services,
            network_context=[],
            origin=self.origin(),
        )

    # -- Negotiation with the environment agent (design D14) -----------------

    def _negotiate(
        self, campaign: str, selections: list[dict[str, Any]]
    ) -> tuple[dict[str, TechniqueEnvironmentRequirements], NegotiationResult]:
        """Negotiate each technique's requirements with the environment agent.

        Every pass asks :func:`evaluate_environment_requirements` about the techniques
        still pending. A technique with an objection is adjusted (``selections`` is
        changed in place) and evaluated again in the next pass, up to
        :func:`negotiation_max_rounds` adjustment rounds. A technique the agent
        cannot adjust, or that still has an objection after the last pass, is marked
        ``not_emulable`` with the code of its last objection. Nothing is provisioned
        and the run never fails because of an objection.

        Returns:
            The final per-technique requirements and the :class:`NegotiationResult`
            with every evaluation, kept for the trace and the approval screen.
        """
        from app.services.ai.agents.env_agent import evaluate_environment_requirements
        from app.services.environment.requirements import (
            NegotiationResult,
            NegotiationRound,
            TechniqueNegotiationStatus,
        )

        max_rounds = negotiation_max_rounds()
        requirements = self._build_environment_requirements(campaign, selections)
        result = NegotiationResult(max_rounds=max_rounds)
        last_objection: dict[str, Objection] = {}
        pending = list(requirements)

        for pass_number in range(1, max_rounds + 2):
            objected: list[str] = []
            for technique_id in pending:
                requirement = requirements[technique_id]
                objection = evaluate_environment_requirements(requirement, self._image_resolver)
                result.rounds.append(
                    NegotiationRound(
                        round=pass_number,
                        technique_id=technique_id,
                        environment_requirements=requirement.model_copy(deep=True),
                        objections=[objection] if objection else [],
                    )
                )
                if objection is None:
                    result.techniques[technique_id] = TechniqueNegotiationStatus(
                        status="planned_emulable"
                    )
                else:
                    last_objection[technique_id] = objection
                    objected.append(technique_id)

            pending = []
            for technique_id in objected:
                adjusted = pass_number <= max_rounds and self._adjust_for_objection(
                    last_objection[technique_id], selections, requirements
                )
                if adjusted:
                    pending.append(technique_id)
                else:
                    result.techniques[technique_id] = TechniqueNegotiationStatus(
                        status="not_emulable", reason_code=last_objection[technique_id].code
                    )
            if not pending:
                break
            result.rounds_used = pass_number
            rebuilt = self._build_environment_requirements(campaign, selections)
            for technique_id, requirement in requirements.items():
                if technique_id not in pending:
                    rebuilt[technique_id] = requirement
            requirements = rebuilt

        return requirements, result

    def _adjust_for_objection(
        self,
        objection: Objection,
        selections: list[dict[str, Any]],
        requirements: dict[str, TechniqueEnvironmentRequirements],
    ) -> bool:
        """Try to change the technique's commands so ``objection`` goes away.

        ``port_conflict`` moves the conflicting ports to free ones. The other
        codes (``os_unsupported``, ``requires_vm``, ``image_unavailable``) have no
        adjustment the agent can make, so the technique ends as ``not_emulable``
        (no Linux fallback, Requirement 7.7). Returns ``True`` when a command changed.
        """
        from app.services.environment.requirements import ObjectionCode

        technique_selections = [
            s for s in selections if s.get("technique_id") == objection.technique_id
        ]
        if objection.code == ObjectionCode.PORT_CONFLICT:
            used = {port for req in requirements.values() for port in req.ports}
            return self._move_ports(technique_selections, objection.detail, used)
        return False

    def _move_ports(
        self, selections: list[dict[str, Any]], detail: str | None, used: set[int]
    ) -> bool:
        """Replace each conflicting port (listed in ``detail``) with a free one."""
        conflicting = [int(p) for p in (detail or "").split(",") if p.strip().isdigit()]
        replacements: dict[int, int] = {}
        candidate = _FALLBACK_PORT_START
        for port in conflicting:
            while candidate in used:
                candidate += 1
            replacements[port] = candidate
            used.add(candidate)
        changed = False
        for selection in selections:
            for command in selection["commands"]:
                text = command.get("command") or ""
                new_text = text
                for old, new in replacements.items():
                    new_text = re.sub(rf"(?<!\d){old}(?!\d)", str(new), new_text)
                if new_text != text:
                    command["command"] = new_text
                    self._reannotate(command, selection.get("technique_id"))
                    changed = True
        if changed:
            self._self_check([c for s in selections for c in s["commands"]])
        return changed

    def _reannotate(self, command: dict[str, Any], technique_id: str | None) -> None:
        """Recompute the Parameter_Source annotation after the command text changed."""
        input_arguments = None
        if technique_id:
            for entry in self._atomic_lookup()(technique_id) or []:
                if (entry.get("command") or "").strip() == command.get("template"):
                    input_arguments = entry.get("input_arguments")
                    break
        command["parameters"] = self._annotate_parameters(command, input_arguments)

    def _build_environment_requirements(
        self, campaign: str, selections: list[dict[str, Any]]
    ) -> dict[str, TechniqueEnvironmentRequirements]:
        """Build one :class:`TechniqueEnvironmentRequirements` per technique (design D13).

        Reads hosts, services, ports and file paths from each technique's final
        commands and detects the target OS with ``detect_params_target_os``. The
        result is deterministic and does no I/O; ``image_hint`` stays ``None`` here
        (the negotiation step resolves it best-effort, task 16.5). A technique
        depends on an earlier one when both cite the same file path.
        """
        # Lazy imports (Req. 1.7): no containment/DTO deps at module import.
        from app.services.ai.agents.env_agent import detect_params_target_os
        from app.services.containment import (
            container_for_ip,
            is_internal_ip,
            parse_command,
        )
        from app.services.environment.operationalization import (
            EnvironmentParameters,
            EnvironmentPlatform,
            TargetHost,
        )
        from app.services.environment.operationalizer import _infer_services
        from app.services.environment.port_extractor import extract_ports
        from app.services.environment.requirements import (
            TechniqueEnvironmentRequirements,
            extract_file_paths,
        )

        requirements: dict[str, TechniqueEnvironmentRequirements] = {}
        file_owner: dict[str, str] = {}

        for selection in selections:
            technique_id = selection.get("technique_id")
            if not technique_id:
                continue
            commands = [command.get("command") or "" for command in selection["commands"]]

            hosts: list[TargetHost] = []
            seen_addresses: set[str] = set()
            ports: set[int] = set()
            files: list[str] = []
            for command_text in commands:
                if not command_text:
                    continue
                ports.update(extract_ports(command_text))
                for path in extract_file_paths(command_text):
                    if path not in files:
                        files.append(path)
                for dest in parse_command(command_text).destinations:
                    if not is_internal_ip(dest.value) or dest.value in seen_addresses:
                        continue
                    seen_addresses.add(dest.value)
                    hosts.append(
                        TargetHost(
                            label=f"host_{len(hosts)}",
                            address=dest.value,
                            container=container_for_ip(dest.value),
                        )
                    )

            services = _infer_services(commands, technique_id)
            target_os = detect_params_target_os(
                EnvironmentParameters(
                    campaign_id=campaign,
                    platform=EnvironmentPlatform.CONTAINER,
                    hosts=hosts,
                    services=services,
                    network_context=[],
                    origin=self.origin(),
                )
            )

            depends_on: list[str] = []
            for path in files:
                owner = file_owner.setdefault(path, technique_id)
                if owner != technique_id and owner not in depends_on:
                    depends_on.append(owner)

            existing = requirements.get(technique_id)
            if existing is not None:
                # Same technique selected twice: merge instead of overwriting.
                hosts = existing.hosts + [
                    h for h in hosts if h.address not in {x.address for x in existing.hosts}
                ]
                ports.update(existing.ports)
                files = existing.files + [f for f in files if f not in existing.files]
                depends_on = existing.depends_on + [
                    d for d in depends_on if d not in existing.depends_on
                ]
                services = [s for s in services if s.description not in existing.services]
                service_names = existing.services + [s.description for s in services]
            else:
                service_names = [s.description for s in services]

            requirements[technique_id] = TechniqueEnvironmentRequirements(
                technique_id=technique_id,
                hosts=hosts,
                target_os=target_os,
                image_hint=None,
                ports=sorted(ports),
                services=service_names,
                files=files,
                depends_on=depends_on,
            )

        return requirements


# ---------------------------------------------------------------------------
# LangGraph node wrapper + persistence hook (task 7.3)
# ---------------------------------------------------------------------------
#
# The ``node`` below is the LangGraph node that drives the Operationalization phase agent inside
# the compiled StateGraph (assembled later in task 14.2). It is a plain
# module-level function ``node(state) -> dict`` returning a *state delta* — the
# ``StateGraph`` merges the returned keys into the running ``AgentState`` — so it
# fits LangGraph's node contract without this module depending on the graph
# assembly (Req. 1.7).
#
# Persistence is deliberately **factored out** of the node (Req. 11.5): the node
# only produces the artifact and writes it into the state; the
# ``persist_phase_output`` helper is the Run_Service hook (tasks 15.x) that, given
# an injected ``Session`` and the owning ``agent_iterations`` row, writes the
# ``agent_phase_outputs`` row (``origin=ai_generated``) within the service's atomic
# per-iteration transaction and links ``params_id`` to the persisted
# ``EnvironmentParameters`` row. Keeping it separate means the node stays pure of
# any DB session (and import-time DB deps) while the Run_Service owns the
# transaction boundary.

__all__ = ["AiOperationalizer", "build_agent", "node", "persist_phase_output"]


def build_agent(
    *,
    chat: Any = None,
    memory: ExperienceMemory | None = None,
    session: Any = None,
    trace_sink: list[dict] | None = None,
    technique_set: list[str] | None = None,
    campaign_platform: str | None = None,
    recorder: Any = None,
    emulability: dict[str, tuple[str, str]] | None = None,
    command_store: Callable[[str, str, str], int | None] | None = None,
    target_plan: TargetPlan | None = None,
    intel: dict[str, Any] | None = None,
) -> AiOperationalizer:
    """Build the Operationalization phase :class:`AiOperationalizer`, resolving collaborators lazily.

    Resolves the LLM chat model (:func:`app.services.ai.llm.make_chat_model`) and
    the RAG :class:`~app.services.ai.memory.ExperienceMemory` on demand so that
    importing this module — and calling :func:`node` without a live backend —
    performs no I/O (Req. 1.7). Any collaborator that cannot be resolved (no
    LLM server config, no DB session for the memory) is simply left unset: the agent
    then degrades to its deterministic selection and proposes without RAG priming,
    so the node stays usable and testable without the LLM server endpoint.

    Args:
        chat: An explicit chat model; when ``None`` the LLM server factory is tried
            lazily and any configuration/import failure degrades to ``None``.
        memory: An explicit :class:`ExperienceMemory`; when ``None`` it is built
            from ``session`` if one is provided, else left unset.
        session: A SQLAlchemy ``Session`` used only to construct the default
            :class:`ExperienceMemory` when ``memory`` is not injected.
        target_plan: The baseline Target_Plan (Plan_Seed) whose role tokens the agent may
            offer to the model when it drafts commands. ``None`` leaves every
            ``{{TARGET_..._IP}}`` token unknown, as before this parameter existed.

    Returns:
        A ready :class:`AiOperationalizer` with whatever collaborators resolved.
    """
    resolved_chat = chat
    if resolved_chat is None:
        try:
            from app.services.ai.llm import make_chat_model

            resolved_chat = make_chat_model()
        except Exception:  # noqa: BLE001 -- degrade to deterministic selection
            resolved_chat = None

    resolved_memory = memory
    if resolved_memory is None and session is not None:
        try:
            from app.services.ai.embedder import build_experience_embedder
            from app.services.ai.memory import ExperienceMemory

            resolved_memory = ExperienceMemory(session, embedder=build_experience_embedder())
        except Exception:  # noqa: BLE001 -- propose without RAG priming
            resolved_memory = None

    # Bind the Atomic Red Team command pool to the request-scoped session so the
    # pool is sourced from the DB-backed Command_Base, never from disk (task
    # 14.1, Req. 12.1, 12.3, 5.2). With no session the lookup is left unset and
    # the agent's own lazy default yields an empty pool (no disk read).
    resolved_atomic: Callable[[str], list[dict]] | None = None
    if session is not None:
        from app.services.ai.tools import tool_atomic_lookup

        resolved_atomic = functools.partial(tool_atomic_lookup, session=session)

    resolved_resolver = None
    if session is not None:
        from app.services.environment.image_resolver import ImageResolver

        # Offline by construction: the negotiation only reads the catalog.
        resolved_resolver = ImageResolver(session)

    return AiOperationalizer(
        chat=resolved_chat,
        memory=resolved_memory,
        atomic_lookup=resolved_atomic,
        trace_sink=trace_sink,
        image_resolver=resolved_resolver,
        technique_set=technique_set,
        campaign_platform=campaign_platform,
        recorder=recorder,
        emulability=emulability,
        command_store=command_store,
        target_plan=target_plan,
        intel=intel,
    )


def resolve_run_package_id(session: Any, run_id: int | None, campaign_id: str) -> int | None:
    """STIX package of the Run: from the manifest provenance, else the campaign's package."""
    from sqlalchemy import select

    from app.models.domain import AgentRun, StixPackage
    from app.services.technique_emulability_classifier import resolve_campaign_package_id

    if run_id is not None:
        manifest = session.execute(
            select(AgentRun.manifest).where(AgentRun.id == run_id)
        ).scalar_one_or_none()
        provenance = (manifest or {}).get("stix_provenance") if isinstance(manifest, dict) else None
        if isinstance(provenance, dict):
            raw_id = provenance.get("package_id")
            if isinstance(raw_id, int) and session.get(StixPackage, raw_id) is not None:
                return raw_id
            version = provenance.get("version")
            if version:
                query = select(StixPackage.id).where(StixPackage.version == str(version))
                if provenance.get("sha256"):
                    query = query.where(StixPackage.sha256 == provenance["sha256"])
                found = session.execute(
                    query.order_by(StixPackage.id.desc()).limit(1)
                ).scalar_one_or_none()
                if found is not None:
                    return found
    return resolve_campaign_package_id(session, campaign_id)


def classify_technique_set(
    session: Any,
    technique_ids: list[str],
    *,
    run_id: int | None = None,
    campaign_id: str = "",
) -> dict[str, tuple[str, str]]:
    """Classify the Run's techniques on the target and commit the rows (task 15.3).

    Uses a short session of its own on the same database as ``session`` and commits
    at once, so the ``technique_emulability`` rows persist even if the Run's working
    transaction is rolled back later. The verdicts are per STIX package: the package
    of the Run (see :func:`resolve_run_package_id`). Returns
    ``{technique_id: (kind, reason_code)}``; an empty dict without a session, without
    ids or without a package.
    """
    if session is None or not technique_ids:
        return {}
    from sqlalchemy.orm import Session

    from app.services.technique_emulability_classifier import ensure_classified

    with Session(bind=session.get_bind()) as own:
        try:
            package_id = resolve_run_package_id(own, run_id, campaign_id)
            if package_id is None:
                return {}
            verdicts = ensure_classified(own, package_id, technique_ids)
            own.commit()
        except Exception:
            own.rollback()
            raise
    return {tid: (verdict.kind.value, verdict.reason_code) for tid, verdict in verdicts.items()}


def empty_outcome(
    technique_set: list[str], emulability: dict[str, tuple[str, str]]
) -> tuple[Any, str] | None:
    """Decide whether the Technique_Set left nothing to operationalize on the target.

    Applies when every technique of the set is ``not_container`` or ``dispensable``
    and at least one is ``not_container``. Returns ``(TerminationCode, message)``:
    ``requires_windows_vm`` when a ``windows_only`` exclusion is among them, otherwise
    ``empty_technique_set`` with the reason codes listed. ``None`` when some technique
    can still be operationalized (or no technique was excluded).
    """
    from app.services.ai.termination import CAUSE_GLOSSARY, TerminationCode

    if not technique_set:
        return None
    verdicts = [emulability.get(tid) for tid in technique_set]
    if any(v is None or v[0] == "container" for v in verdicts):
        return None
    excluded = sorted(
        {
            (tid, v[1])
            for tid, v in zip(technique_set, verdicts, strict=True)
            if v and v[0] == "not_container"
        }
    )
    if not excluded:
        return None
    if any(reason == "windows_only" for _, reason in excluded):
        windows = TerminationCode.REQUIRES_WINDOWS_VM
        return windows, CAUSE_GLOSSARY[windows]
    codes = sorted({reason for _, reason in excluded})
    message = (
        "No technique of the Technique_Set can be emulated in a Docker Linux container. "
        "Excluded as not_container: "
        + ", ".join(f"{tid}={reason}" for tid, reason in excluded)
        + f" (reason codes: {', '.join(codes)})."
    )
    return TerminationCode.EMPTY_TECHNIQUE_SET, message


class OperationalizationEmptyError(RuntimeError):
    """Raised by the node when the Run was failed with a named cause at the end of the phase.

    The Run row already holds the termination cause (written before this is raised), so
    the generic failure path only closes the Run's working transaction.
    """

    def __init__(self, code: Any, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.node = "operationalize"


def _techniques_from_state(state: AgentState, session: Any = None) -> FlowView:
    """Read the campaign's ATT&CK techniques from ``stix_campaign_techniques``.

    The operationalizer seam (``operationalize(campaign, flow)``) walks
    ``flow.nodes``, so the techniques are handed over as a :class:`FlowView` with
    one node per technique (``node_id`` = ``technique_id``) and no edges: the
    operationalization no longer depends on a generated flow (Req. 5.6).

    The campaign is resolved from ``state["campaign_id"]`` as its ``curated_slug``
    or ``stix_id`` in the most recently downloaded STIX package. Without a
    session, with an unknown campaign or with no techniques, an empty
    (non-curated, unavailable) :class:`FlowView` is returned so the node degrades
    to a suppressed operationalization instead of raising (Req. 8.1).
    """
    from app.services.flow.flow_view import FlowNodeView, FlowView

    campaign_id = state.get("campaign_id", "") or ""
    empty = FlowView(
        campaign_id=campaign_id,
        name=campaign_id,
        curated=False,
        can_advance=False,
        unavailable=True,
    )
    if session is None or not campaign_id:
        return empty

    from sqlalchemy import or_, select

    from app.models.domain import StixCampaign, StixCampaignTechnique, StixPackage

    campaign = session.execute(
        select(StixCampaign)
        .join(StixPackage, StixPackage.id == StixCampaign.package_id)
        .where(
            or_(
                StixCampaign.curated_slug == campaign_id,
                StixCampaign.stix_id == campaign_id,
            )
        )
        .order_by(StixPackage.downloaded_at.desc(), StixPackage.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    if campaign is None:
        return empty

    rows = (
        session.execute(
            select(StixCampaignTechnique)
            .where(StixCampaignTechnique.campaign_id == campaign.id)
            .order_by(StixCampaignTechnique.id)
        )
        .scalars()
        .all()
    )
    if not rows:
        return empty

    return FlowView(
        campaign_id=campaign_id,
        name=campaign.name or campaign_id,
        curated=bool(campaign.curated),
        can_advance=True,
        nodes=[
            FlowNodeView(
                node_id=row.technique_id,
                technique_id=row.technique_id,
                technique_name=row.technique_name,
                tactic=row.tactic,
            )
            for row in rows
        ],
        edges=[],
    )


def node(state: AgentState, *, session: Any = None) -> dict:
    """LangGraph node. Writes the Phase_Log of the attempt, also when it fails."""
    from app.services.ai.phase_log import begin_phase_log, finish_phase_log

    resolved_session = session if session is not None else state.get("_session")
    recorder = begin_phase_log(state, "operationalization", resolved_session)
    sink: list[dict] = []
    failure: BaseException | None = None
    delta: dict | None = None
    try:
        delta = _run_node(state, session, sink, recorder)
        return delta
    except BaseException as exc:
        failure = exc
        raise
    finally:
        finish_phase_log(
            recorder,
            failed=failure is not None,
            traces=sink,
            output=((delta or {}).get("artifacts") or {}).get("operationalization"),
            exc=failure,
            session=resolved_session,
        )


def _build_plan_seed(
    run_id: int | None, technique_set: list[str], session: Any = None
) -> TargetPlan | None:
    """Build the Plan_Seed the agent may offer as role tokens, or ``None`` when it cannot.

    Calls the same :meth:`~app.services.environment.target_plan.RuleTargetPlanner.seed`
    the environment phase's ``env_agent._build_target_context`` calls, with the same
    ``run_id`` and ``technique_set`` — the seed is a pure function of those two inputs
    (plus the emulability verdicts already stored for the Run), so building it here and
    again in the environment phase yields the identical Target_Specs and baseline
    Network_Specs for a given Run (same role keys, same plan hash before refinement).
    That identity is what lets ``plan_targets`` later match the roles the commands
    approved here already reference (Req. 3.1, 3.2, 20.2).

    Returns ``None`` without raising when the run id is unknown or no session is
    available: the agent then offers no role token, exactly as before this
    parameter existed, and the environment phase still fails closed on
    ``missing_target_context``/``plan_targets`` rather than operating on a guess.
    """
    if not isinstance(run_id, int) or isinstance(run_id, bool) or session is None:
        return None

    from app.services.environment.target_plan import RuleTargetPlanner

    return RuleTargetPlanner().seed(session, run_id, technique_set)


def _run_node(state: AgentState, session: Any, sink: list[dict], recorder: Any = None) -> dict:
    """Operationalize the campaign techniques.

    Builds the :class:`AiOperationalizer` with lazily-resolved collaborators
    (:func:`build_agent`), reads the campaign techniques from ``stix_campaign_techniques``,
    calls :meth:`AiOperationalizer.operationalize` and writes the serialized
    result into the returned **state delta** under
    ``artifacts.operationalization`` (``origin=ai_generated`` — Req. 2.4). The node
    performs no persistence itself; the Run_Service drives
    :func:`persist_phase_output` to write the ``agent_phase_outputs`` row within
    its atomic per-iteration transaction (Req. 11.5).

    The returned dict preserves the rest of ``state["artifacts"]`` so the attack flow and
    any other phase output already present survive the merge. A ``history`` entry
    records the node's pass for the append-only trace.

    Args:
        state: The running :class:`~app.services.ai.state.AgentState`.

    Returns:
        A state delta: the updated ``artifacts`` (with ``operationalization``
        serialized) plus a one-element ``history`` trace.
    """
    campaign_id = state.get("campaign_id", "") or ""

    # Local trace sink injected into the agent: it appends its AgentTrace at its
    # LLM call sites; we stamp the current iteration and return it under the
    # append-only ``traces`` channel (design §A). The ``Annotated[list[dict], add]``
    # reducer merges it. The sink is passed through the constructor (not
    # ``operationalize``) so the seam signature is unchanged. The ``node`` wrapper
    # owns the list so a failed phase still logs what it collected.
    # The session is threaded by ``build_graph`` as a bound kwarg so the agent's
    # Atomic Red Team command pool and RAG come from the DATABASE, never from disk
    # (task 14.1, Req. 12.1, 12.3, 5.2). A legacy ``state["_session"]`` channel is
    # honoured so direct callers/tests keep working.
    resolved_session = session if session is not None else state.get("_session")
    technique_set = list(state.get("technique_set") or [])
    # Steps come from the Dependency_Graph of the flow phase, in topological order.
    # Without a flow artifact the campaign techniques are used, in Technique_Set order.
    flow = ordered_flow_from_payload((state.get("artifacts") or {}).get("flow"), campaign_id)
    if flow is None:
        flow = _techniques_from_state(state, resolved_session)
        if technique_set:
            rank = {tid: index for index, tid in enumerate(technique_set)}
            flow.nodes.sort(key=lambda n: rank.get(n.technique_id, len(rank)))
    run_id = state.get("run_id") if isinstance(state.get("run_id"), int) else None
    target_plan = _build_plan_seed(run_id, technique_set, resolved_session)

    # Emulability is decided on the target, here, for the Run's techniques only. The
    # rows are committed by a short session of their own (see classify_technique_set).
    classify_ids = technique_set or [
        n.technique_id for n in getattr(flow, "nodes", []) or [] if getattr(n, "technique_id", None)
    ]
    emulability = classify_technique_set(
        resolved_session,
        list(dict.fromkeys(classify_ids)),
        run_id=run_id,
        campaign_id=campaign_id,
    )

    from app.services.ai.agent_commands import make_command_store, run_model_name

    agent = build_agent(
        session=resolved_session,
        trace_sink=sink,
        technique_set=technique_set,
        campaign_platform=state.get("campaign_platform"),
        recorder=recorder,
        emulability=emulability,
        command_store=make_command_store(
            resolved_session,
            run_id=run_id,
            model=run_model_name(resolved_session, run_id),
        ),
        target_plan=target_plan,
        intel=(state.get("artifacts") or {}).get("intel") or None,
    )
    produced = agent.operationalize(campaign_id, flow)

    _record_exclusions_and_maybe_fail(
        resolved_session, run_id, agent, technique_set or classify_ids, emulability
    )

    iteration = state.get("iteration", 0)
    for trace in sink:
        if trace.get("iteration") is None:
            trace["iteration"] = iteration

    existing_artifacts = dict(state.get("artifacts") or {})
    existing_artifacts["operationalization"] = produced.model_dump(mode="json")

    return {
        "artifacts": existing_artifacts,
        "history": [
            {
                "node": "operationalize",
                "campaign_id": campaign_id,
                "origin": produced.origin.value,
                "has_abilities": produced.abilities is not None,
                "host_count": len(produced.parameters.hosts),
                "service_count": len(produced.parameters.services),
            }
        ],
        "traces": sink,
    }


def _record_exclusions_and_maybe_fail(
    session: Any,
    run_id: int | None,
    agent: AiOperationalizer,
    technique_set: list[str],
    emulability: dict[str, tuple[str, str]],
) -> None:
    """Append the not_container exclusions to the Run_Manifest and fail an empty Run.

    The store writes through its own session and commits at once, so both survive the
    rollback of the working session that follows a failed phase. When nothing is left
    to operationalize on the target the Run is failed with its named cause
    (``requires_windows_vm`` or ``empty_technique_set``) and
    :class:`OperationalizationEmptyError` is raised; the generic failure path then
    finds the Run already terminal and keeps that cause.
    """
    outcome = empty_outcome(list(dict.fromkeys(technique_set)), emulability)
    if run_id is None or session is None:
        if outcome is not None:
            raise OperationalizationEmptyError(*outcome)
        return

    from sqlalchemy.orm import Session

    from app.services.ai.run_state import RunStateStore

    bind = session.get_bind()
    store = RunStateStore(session_factory=lambda: Session(bind=bind))
    if agent.exclusions:
        store.append_exclusions(run_id, list(agent.exclusions))
    if outcome is not None:
        code, message = outcome
        store.fail_before_start(run_id, code, message, None, phase="operationalization")
        raise OperationalizationEmptyError(code, message)


def persist_phase_output(
    session: Any,
    iteration_id: int,
    produced: ProducedOperationalization,
    *,
    persist_parameters: bool = True,
    trace: dict | None = None,
) -> Any:
    """Run_Service hook: persist the Operationalization phase output as an ``agent_phase_outputs`` row.

    Factored out of :func:`node` so the ``AgentRunService`` (tasks 15.x) can drive
    it inside its atomic per-iteration transaction (Req. 11.5): the node stays
    free of any DB session, and this helper owns only the row assembly — it
    ``add``s and ``flush``es onto the **injected** ``session`` but never commits,
    leaving the transaction boundary to the caller.

    It writes one :class:`~app.models.domain.AgentPhaseOutput` for the
    operationalization phase with ``origin=ai_generated`` (Req. 2.4) and the
    serialized :class:`ProducedOperationalization` as the JSON ``payload``. When
    ``persist_parameters`` is true it first persists the derived
    :class:`EnvironmentParameters` as an
    :class:`~app.models.domain.EnvironmentParametersRow` (``origin=ai_generated``)
    and links its id via ``params_id`` — the ``params_id`` branch of the
    per-phase-output FK, exactly as the attack flow phase output links ``flow_id`` (design
    §agent_phase_outputs).

    Args:
        session: The injected SQLAlchemy ``Session`` (the Run_Service's unit of
            work). This helper only ``add``/``flush``es; it does not commit.
        iteration_id: The owning ``agent_iterations`` row id.
        produced: The Operationalization phase artifact to persist.
        persist_parameters: When true, persist the derived
            :class:`EnvironmentParameters` and link ``params_id``; when false, the
            caller already holds a params row (or none applies) and only the
            phase-output row is written.
        trace: The matching :class:`~app.services.ai.state.AgentTrace` dict the
            Run_Service looked up from ``final_state["traces"]`` by
            ``(phase, iteration)``. When supplied, one 1:1 ``agent_phase_traces``
            row is written for the just-flushed phase output in the SAME flush,
            inside the Run_Service's existing SAVEPOINT (Req. 2.1, 2.5). Absent
            processing elements are carried with the explicit ``None`` sentinel.

    Returns:
        The persisted :class:`~app.models.domain.AgentPhaseOutput` instance
        (flushed, so its ``id`` and ``params_id`` are populated).
    """
    # Imported lazily so importing this module needs no DB/model deps (Req. 1.7).
    from app.models.domain import AgentPhaseOutput, EnvironmentParametersRow
    from app.models.enums import AgentPhase, TranslationSource

    params_id: int | None = None
    if persist_parameters:
        parameters = produced.parameters
        params_row = EnvironmentParametersRow(
            campaign_id=parameters.campaign_id,
            platform=parameters.platform,
            content=parameters.model_dump(mode="json"),
            origin=TranslationSource.AI_GENERATED,
            created_at=_utcnow(),
        )
        session.add(params_row)
        session.flush()
        params_id = params_row.id

    phase_output = AgentPhaseOutput(
        iteration_id=iteration_id,
        phase=AgentPhase.OPERATIONALIZATION,
        origin=TranslationSource.AI_GENERATED,
        payload=produced.model_dump(mode="json"),
        params_id=params_id,
    )
    session.add(phase_output)
    session.flush()

    # Write the 1:1 Audit_Trace row for this phase output in the same flush, so
    # it lands inside the Run_Service's per-iteration SAVEPOINT (Req. 2.1, 2.5).
    from app.services.ai.agents._trace import persist_phase_trace

    persist_phase_trace(session, phase_output, trace)
    return phase_output


def _utcnow():
    """Naive-UTC timestamp for the persisted ``EnvironmentParameters`` row.

    Reuses the project's canonical ``_utcnow`` so the agent's rows carry the same
    naive-UTC convention as every other row; imported lazily to keep this module
    import free of DB deps (Req. 1.7).
    """
    from app.models.domain import _utcnow as _domain_utcnow

    return _domain_utcnow()
