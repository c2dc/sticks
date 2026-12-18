"""Log_Exporter: builds the Log_Bundle the researcher sends to the advisor.

This module writes the core of the bundle: ``README.md``, ``summary.csv`` and, per
Run, ``manifest.json``, the ``phases/`` files, ``dependency_graph.json`` and
``step_arguments.json``. It also writes ``stix/provenance.json``, the optional original
STIX bundle and, per campaign with two or more Runs, ``comparison/<campaign>.json``.

Layout (``<root>`` is ``sticks-logs``)::

    <root>/README.md
    <root>/summary.csv
    <root>/run-<id>/manifest.json
    <root>/stix/provenance.json
    <root>/stix/<sha256>.json                (only when include_stix is true)
    <root>/run-<id>/dependency_graph.json
    <root>/run-<id>/step_arguments.json
    <root>/run-<id>/targets.json
    <root>/comparison/<campaign>.json        (2 or more Runs of the campaign)
    <root>/run-<id>/phases/01-flow.json
    <root>/run-<id>/phases/02-operationalization.json
    <root>/run-<id>/phases/03-environment.json

All files are UTF-8 and every JSON file is indented. The exporter only reads the
database; it never changes stored data. Output goes to the OS temp directory.

_Requirements: 3.4, 3.5, 3.6, 5.1, 5.8, 11.4, 12.1, 12.2, 12.3, 12.4, 12.6, 12.7_
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import re
import tempfile
import zipfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models.domain import (
    AgentIteration,
    AgentPhaseOutput,
    AgentRun,
    Case,
    PhaseLog,
    RunTarget,
    TargetIpLease,
    TargetNetworkLease,
)
from app.models.enums import AgentRunStatus
from app.services.ai.dependency_graph import (
    DependencyGraph,
    GraphEdge,
    GraphNode,
    topological_order,
)
from app.services.ai.phase_log import redact
from app.services.ai.run_manifest import compare_manifests
from app.services.ai.termination import CAUSE_GLOSSARY, STATUS_GLOSSARY
from app.services.stix.bundle_store import BundleStore, get_bundle_store

__all__ = [
    "BUNDLE_ROOT",
    "PHASE_FILES",
    "LogExporter",
    "export_root_dir",
    "read_only_session",
]

BUNDLE_ROOT = "sticks-logs"

# Phase name -> file stem, in pipeline order.
PHASE_FILES: tuple[tuple[str, str], ...] = (
    ("flow", "01-flow"),
    ("operationalization", "02-operationalization"),
    ("environment", "03-environment"),
)

_SUMMARY_COLUMNS = (
    "run_id",
    "campaign_id",
    "campaign_name",
    "status",
    "termination_cause_code",
    "termination_cause_message",
    "error_text",
    "campaign_platform",
    "started_at",
    "ended_at",
)


def export_root_dir() -> Path:
    """Return ``<OS temp>/sticks/exports`` (never inside the repository)."""
    return Path(tempfile.gettempdir()) / "sticks" / "exports"


@contextmanager
def read_only_session() -> Iterator[Session]:
    """Open a session that cannot change stored data.

    On PostgreSQL the transaction is declared ``READ ONLY``. On every backend the
    session never commits and always rolls back on exit.
    """
    from app.db.session import get_engine

    engine = get_engine()
    session = Session(bind=engine, autoflush=False, expire_on_commit=False, future=True)
    try:
        if engine.dialect.name == "postgresql":
            session.execute(text("SET TRANSACTION READ ONLY"))
        yield session
    finally:
        session.rollback()
        session.close()


def _iso(value: dt.datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False, default=str) + "\n",
        encoding="utf-8",
    )


_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]")


def _safe_name(value: str) -> str:
    return _SAFE_NAME_RE.sub("_", value) or "campaign"


def _graph_document(flow_payload: dict[str, Any]) -> dict[str, Any] | None:
    """Rebuild the Dependency_Graph from a flow payload, nodes in topological order."""
    content = flow_payload.get("content")
    if not isinstance(content, dict):
        content = flow_payload
    nodes: dict[str, GraphNode] = {}
    for raw in content.get("structural_nodes") or []:
        step_id, technique_id = raw.get("node_id"), raw.get("technique_id")
        if isinstance(step_id, str) and isinstance(technique_id, str) and step_id not in nodes:
            nodes[step_id] = GraphNode(
                step_id=step_id,
                technique_id=technique_id,
                technique_name=raw.get("technique_name"),
                tactic=raw.get("tactic"),
            )
    if not nodes:
        return None

    def edges_of(key: str) -> list[GraphEdge]:
        return [
            GraphEdge(source=e["de"], target=e["para"], origin=e.get("origin") or "agent_inferred")
            for e in content.get(key) or []
            if e.get("de") in nodes and e.get("para") in nodes
        ]

    edges = edges_of("arestas")
    removed = edges_of("removed_edges")
    for edge in edges:
        nodes[edge.target].depends_on.append(edge.source)
    for node in nodes.values():
        node.depends_on = sorted(set(node.depends_on))
    graph = DependencyGraph(nodes=list(nodes.values()), edges=edges, removed_edges=removed)
    order = topological_order(graph)
    graph.nodes = [nodes[step] for step in order]
    cycles = content.get("cycles")
    return {
        "topological_order": order,
        "nodes": [n.model_dump(mode="json") for n in graph.nodes],
        "edges": [e.model_dump(mode="json") for e in graph.edges],
        "removed_edges": [e.model_dump(mode="json") for e in graph.removed_edges],
        "cycles": cycles if isinstance(cycles, list) else [],
    }


def _step_arguments_document(op_payload: dict[str, Any]) -> dict[str, Any] | None:
    """Extract the commands and argument values per step from an operationalization payload.

    ``step_id`` is the flow node id stored on each ability (the same id as in
    ``dependency_graph.json``). It falls back to the ability id when the node id is absent.
    ``ability_id`` always carries the original ability id.
    """
    abilities = [
        a for a in (op_payload.get("abilities") or {}).get("abilities") or [] if isinstance(a, dict)
    ]
    steps = [
        {
            "step_id": ability.get("node_id") or ability.get("ability_id"),
            "ability_id": ability.get("ability_id"),
            "technique_id": ability.get("technique_id"),
            "commands": [
                {
                    "name": executor.get("name"),
                    "platform": executor.get("platform"),
                    "command_ref": executor.get("command_ref"),
                    "source": executor.get("source"),
                    "template": executor.get("template"),
                    "command": executor.get("command"),
                    "parameters": executor.get("parameters") or [],
                }
                for executor in ability.get("executors") or []
            ],
        }
        for ability in abilities
    ]
    return {"steps": steps} if steps else None


def _is_terminal(status: AgentRunStatus) -> bool:
    info = STATUS_GLOSSARY.get(status)
    return bool(info and info.terminal)


def _termination_cause(run: AgentRun) -> dict[str, Any] | None:
    """Return the stored termination cause, or ``None`` when the Run has none."""
    return dict(run.termination_cause) if run.termination_cause else None


def _error_text(run: AgentRun) -> str:
    """Return the Run's free-text error, falling back to its serialized failure."""
    if run.error:
        return run.error
    if run.failure:
        return json.dumps(run.failure, ensure_ascii=False, default=str)
    return ""


def render_readme() -> str:
    """Render ``README.md`` from the status and cause glossaries (Req. 12.2)."""
    lines: list[str] = [
        "# Sticks log bundle",
        "",
        "This bundle describes agent Runs of the Sticks pipeline. Every file is UTF-8. "
        "Every JSON file is indented.",
        "",
        "## Run status",
        "",
        "| Status | Terminal | Meaning |",
        "|---|---|---|",
    ]
    for status, info in STATUS_GLOSSARY.items():
        lines.append(f"| `{status.value}` | {'yes' if info.terminal else 'no'} | {info.meaning} |")
    lines += ["", "## Termination cause codes", "", "| Code | Meaning |", "|---|---|"]
    for code, meaning in CAUSE_GLOSSARY.items():
        lines.append(f"| `{code.value}` | {meaning} |")
    lines += [
        "",
        "A terminal Run without a stored cause is exported with a null cause.",
        "",
        "## Files",
        "",
        "| File | Content |",
        "|---|---|",
        "| `README.md` | This file. |",
        "| `summary.csv` | One row per Run: Run id, campaign, status, termination cause, "
        "error text, campaign platform, start and end times. |",
        "| `run-<id>/manifest.json` | The Run_Manifest: model profile, sampling, prompt versions, "
        "STIX provenance, platform, technique set and exclusions. |",
        "| `run-<id>/targets.json` | The dynamic targets of the Run: `run_targets` rows, "
        "network leases and address leases (empty lists when the Run planned no targets). |",
        "| `run-<id>/phases/01-flow.json` | Phase_Log of the flow phase. |",
        "| `run-<id>/phases/02-operationalization.json` | Phase_Log of the operationalization phase. |",
        "| `run-<id>/phases/03-environment.json` | Phase_Log of the environment phase. |",
        "| `run-<id>/dependency_graph.json` | Ordering of the steps, in topological order "
        "(`no_data` when the Run produced no flow). |",
        "| `run-<id>/step_arguments.json` | Command arguments per step "
        "(`no_data` when the Run produced none). |",
        "| `stix/provenance.json` | Version, URL and hash of the STIX bundle used "
        "and verification result per Run. `stix/<sha256>.json` is the original bundle, "
        "included only when requested. |",
        "| `comparison/<campaign>.json` | Field-by-field manifest comparison, written when two or "
        "more Runs of one campaign are exported. |",
        "",
        'A phase file with `"status": "no_data"` means the Run has no data for that phase. '
        "It repeats the Termination_Cause of the Run so the reason is visible.",
        "",
        "## Known limits",
        "",
        "- Host names in commands are detected only inside URLs (`scheme://host`) and UNC paths "
        "(`\\\\host`). IPv4 and IPv6 literals are detected anywhere. A bare file name such as "
        "`evil.exe` is not treated as a host.",
        "- Configuration secrets (API keys, tokens) are redacted from phase logs. "
        "Atomic argument values such as `passw0rd` are kept, because they are part of the study.",
        "",
    ]
    return "\n".join(lines)


class LogExporter:
    """Builds the Log_Bundle from a read-only database session."""

    def __init__(
        self,
        session: Session,
        output_dir: Path | None = None,
        bundle_store: BundleStore | None = None,
    ) -> None:
        self._session = session
        self._output_dir = output_dir or export_root_dir()
        self._bundle_store = bundle_store

    # -- public API --------------------------------------------------------

    def build(self, run_ids: Sequence[int] | None = None, include_stix: bool = False) -> Path:
        """Write the bundle tree, zip it under the output directory and return the zip path."""
        self._output_dir.mkdir(parents=True, exist_ok=True)
        stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%S%fZ")
        tree = self._output_dir / f"{BUNDLE_ROOT}-{stamp}"
        self.write_tree(tree / BUNDLE_ROOT, run_ids, include_stix)
        zip_path = self._output_dir / f"{BUNDLE_ROOT}-{stamp}.zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
            for file in sorted(tree.rglob("*")):
                if file.is_file():
                    archive.write(file, file.relative_to(tree).as_posix())
        return zip_path

    def write_tree(
        self,
        root: Path,
        run_ids: Sequence[int] | None = None,
        include_stix: bool = False,
    ) -> list[Path]:
        """Write the bundle files under ``root`` and return the written paths (Req. 12.1)."""
        runs = self._load_runs(run_ids)
        written: list[Path] = []

        readme = root / "README.md"
        readme.parent.mkdir(parents=True, exist_ok=True)
        readme.write_text(render_readme(), encoding="utf-8")
        written.append(readme)

        campaigns = self._campaign_names({run.campaign_id for run in runs})
        summary = root / "summary.csv"
        summary.write_text(self._render_summary(runs, campaigns), encoding="utf-8", newline="")
        written.append(summary)

        for run in runs:
            written.extend(self._write_run(root / f"run-{run.id}", run))

        written.extend(self._write_stix(root / "stix", runs, include_stix))
        written.extend(self._write_comparisons(root / "comparison", runs))
        return written

    # -- loading -----------------------------------------------------------

    def _load_runs(self, run_ids: Sequence[int] | None) -> list[AgentRun]:
        stmt = select(AgentRun).order_by(AgentRun.id)
        if run_ids:
            stmt = stmt.where(AgentRun.id.in_(list(run_ids)))
        return list(self._session.scalars(stmt))

    def _campaign_names(self, campaign_ids: set[str]) -> dict[str, str]:
        if not campaign_ids:
            return {}
        rows = self._session.execute(
            select(Case.id, Case.name).where(Case.id.in_(campaign_ids))
        ).all()
        return dict(rows)  # type: ignore[arg-type]

    # -- summary.csv -------------------------------------------------------

    def _render_summary(self, runs: Sequence[AgentRun], campaigns: dict[str, str]) -> str:
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        writer.writerow(_SUMMARY_COLUMNS)
        for run in runs:
            cause = _termination_cause(run) or {}
            manifest = run.manifest or {}
            writer.writerow(
                [
                    run.id,
                    run.campaign_id,
                    campaigns.get(run.campaign_id, ""),
                    run.status.value,
                    cause.get("code", ""),
                    cause.get("message", ""),
                    _error_text(run),
                    manifest.get("campaign_platform") or "",
                    _iso(run.created_at) or "",
                    (_iso(run.updated_at) or "") if _is_terminal(run.status) else "",
                ]
            )
        return buffer.getvalue()

    # -- per-run files -----------------------------------------------------

    def _write_run(self, run_dir: Path, run: AgentRun) -> list[Path]:
        cause = _termination_cause(run)
        written: list[Path] = []

        manifest_path = run_dir / "manifest.json"
        if run.manifest:
            _write_json(manifest_path, run.manifest)
        else:
            _write_json(manifest_path, {"status": "no_data", "termination_cause": cause})
        written.append(manifest_path)

        targets_path = run_dir / "targets.json"
        _write_json(targets_path, self._targets_document(run))
        written.append(targets_path)

        logs = self._phase_logs(run.id)
        outputs = self._phase_outputs(run.id)
        written.extend(self._write_structure_files(run_dir, run, cause, outputs))
        for phase, stem in PHASE_FILES:
            path = run_dir / "phases" / f"{stem}.json"
            _write_json(
                path,
                self._phase_document(
                    run, phase, cause, logs.get(phase, []), outputs.get(phase, [])
                ),
            )
            written.append(path)
        return written

    # -- targets (dynamic target provisioning, Req. 16.3) ---------------------

    def _targets_document(self, run: AgentRun) -> dict[str, Any]:
        """Return the Run_Target rows and the network and address leases of a Run.

        Lists are empty when the Run never reached target planning. The JSON columns
        of ``run_targets`` go through the Phase_Log ``redact`` function.
        """
        session = self._session
        targets = session.scalars(
            select(RunTarget).where(RunTarget.run_id == run.id).order_by(RunTarget.id)
        )
        networks = session.scalars(
            select(TargetNetworkLease)
            .where(TargetNetworkLease.run_id == run.id)
            .order_by(TargetNetworkLease.id)
        )
        addresses = session.scalars(
            select(TargetIpLease).where(TargetIpLease.run_id == run.id).order_by(TargetIpLease.id)
        )
        return {
            "run_id": run.id,
            "run_targets": [
                {
                    "role_key": row.role_key,
                    "container_name": row.container_name,
                    "container_id": row.container_id,
                    "status": row.status,
                    "spec": redact(row.spec),
                    "image_ref": row.image_ref,
                    "image_digest": row.image_digest,
                    "image_source": row.image_source,
                    "prepared_image_ref": row.prepared_image_ref,
                    "build_hash": row.build_hash,
                    "preparation": redact(row.preparation),
                    "step_ids": row.step_ids,
                    "created_at": _iso(row.created_at),
                    "removed_at": _iso(row.removed_at),
                }
                for row in targets
            ],
            "network_leases": [
                {
                    "network_key": row.network_key,
                    "network_name": row.network_name,
                    "network_id": row.network_id,
                    "subnet": row.subnet,
                    "gateway": row.gateway,
                    "attacker_reachable": row.attacker_reachable,
                    "depth": row.depth,
                    "rationale": row.rationale,
                    "plan_source": row.plan_source,
                    "hint_cidr": row.hint_cidr,
                    "hint_honored": row.hint_honored,
                    "state": row.state,
                    "leased_at": _iso(row.leased_at),
                    "released_at": _iso(row.released_at),
                }
                for row in networks
            ],
            "address_leases": [
                {
                    "role_key": row.role_key,
                    "network_key": row.network_key,
                    "subnet": row.subnet,
                    "ip": row.ip,
                    "state": row.state,
                    "leased_at": _iso(row.leased_at),
                    "released_at": _iso(row.released_at),
                }
                for row in addresses
            ],
        }

    # -- dependency graph and step arguments (Req. 5.1, 5.8) -----------------

    @staticmethod
    def _latest_payload(outputs: dict[str, list[dict[str, Any]]], phase: str) -> dict[str, Any]:
        for entry in reversed(outputs.get(phase, [])):
            payload = entry.get("payload")
            if isinstance(payload, dict) and payload:
                return payload
        return {}

    def _write_structure_files(
        self,
        run_dir: Path,
        run: AgentRun,
        cause: dict[str, Any] | None,
        outputs: dict[str, list[dict[str, Any]]],
    ) -> list[Path]:
        flow_payload = self._latest_payload(outputs, "flow")
        op_payload = self._latest_payload(outputs, "operationalization")
        no_data = {"status": "no_data", "run_id": run.id, "termination_cause": cause}

        graph = _graph_document(flow_payload)
        graph_path = run_dir / "dependency_graph.json"
        _write_json(graph_path, {"run_id": run.id, **graph} if graph else no_data)

        arguments = _step_arguments_document(op_payload)
        arguments_path = run_dir / "step_arguments.json"
        _write_json(arguments_path, {"run_id": run.id, **arguments} if arguments else no_data)
        return [graph_path, arguments_path]

    # -- STIX provenance (Req. 3.4, 3.5, 3.6) ---------------------------------

    def _store(self) -> BundleStore | None:
        if self._bundle_store is None:
            try:
                self._bundle_store = get_bundle_store()
            except (OSError, ValueError):  # settings unavailable: report instead of failing
                return None
        return self._bundle_store

    def _verify(self, sha256: str | None) -> str:
        """Return ``ok``, ``missing``, ``hash_mismatch``, ``not_recorded`` or ``unverified``."""
        if not sha256:
            return "not_recorded"
        store = self._store()
        if store is None:
            return "unverified"
        return store.verify(sha256)  # never raises

    def _write_stix(
        self, stix_dir: Path, runs: Sequence[AgentRun], include_stix: bool
    ) -> list[Path]:
        verification: dict[str, str] = {}
        entries: list[dict[str, Any]] = []
        for run in runs:
            provenance = dict((run.manifest or {}).get("stix_provenance") or {})
            sha256 = provenance.get("sha256")
            if sha256 and sha256 not in verification:
                verification[sha256] = self._verify(sha256)
            entries.append(
                {
                    "run_id": run.id,
                    "version": provenance.get("version"),
                    "source_url": provenance.get("source_url"),
                    "downloaded_at": provenance.get("downloaded_at"),
                    "sha256": sha256,
                    "verification": verification[sha256] if sha256 else "not_recorded",
                }
            )

        written: list[Path] = []
        bundle_files: dict[str, str] = {}
        if include_stix:
            for sha256, status in verification.items():
                if status != "ok":
                    bundle_files[sha256] = f"not_included:{status}"
                    continue
                target = stix_dir / f"{sha256}.json"
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    source = self._store()
                    if source is None:
                        raise OSError("bundle store unavailable")
                    target.write_bytes(source.open(sha256))
                except (OSError, ValueError):
                    bundle_files[sha256] = "not_included:missing"
                    continue
                bundle_files[sha256] = target.name
                written.append(target)

        provenance_path = stix_dir / "provenance.json"
        _write_json(
            provenance_path,
            {
                "include_stix": include_stix,
                "runs": entries,
                "bundles": [
                    {
                        "sha256": sha256,
                        "verification": status,
                        **({"file": bundle_files[sha256]} if include_stix else {}),
                    }
                    for sha256, status in verification.items()
                ],
            },
        )
        written.insert(0, provenance_path)
        return written

    # -- comparison (Req. 11.4) -----------------------------------------------

    def _write_comparisons(self, directory: Path, runs: Sequence[AgentRun]) -> list[Path]:
        """Write one file per campaign with two or more Runs; every pair is compared."""
        by_campaign: dict[str, list[AgentRun]] = {}
        for run in runs:
            by_campaign.setdefault(run.campaign_id, []).append(run)
        written: list[Path] = []
        for campaign_id, group in by_campaign.items():
            if len(group) < 2:
                continue
            comparisons = [
                {
                    "run_a": a.id,
                    "run_b": b.id,
                    "fields": [
                        row.model_dump(mode="json")
                        for row in compare_manifests(a.manifest or {}, b.manifest or {})
                    ],
                }
                for index, a in enumerate(group)
                for b in group[index + 1 :]
            ]
            path = directory / f"{_safe_name(campaign_id)}.json"
            _write_json(path, {"campaign_id": campaign_id, "comparisons": comparisons})
            written.append(path)
        return written

    def _phase_logs(self, run_id: int) -> dict[str, list[PhaseLog]]:
        stmt = (
            select(PhaseLog)
            .where(PhaseLog.run_id == run_id)
            .order_by(PhaseLog.phase, PhaseLog.attempt)
        )
        grouped: dict[str, list[PhaseLog]] = {}
        for row in self._session.scalars(stmt):
            grouped.setdefault(row.phase, []).append(row)
        return grouped

    def _phase_outputs(self, run_id: int) -> dict[str, list[dict[str, Any]]]:
        stmt = (
            select(AgentPhaseOutput, AgentIteration.index)
            .join(AgentIteration, AgentIteration.id == AgentPhaseOutput.iteration_id)
            .where(AgentIteration.run_id == run_id)
            .order_by(AgentIteration.index, AgentPhaseOutput.id)
        )
        grouped: dict[str, list[dict[str, Any]]] = {}
        for output, iteration_index in self._session.execute(stmt).all():
            grouped.setdefault(output.phase.value, []).append(
                {
                    "iteration": iteration_index,
                    "created_at": _iso(output.created_at),
                    "payload": output.payload,
                }
            )
        return grouped

    @staticmethod
    def _phase_document(
        run: AgentRun,
        phase: str,
        cause: dict[str, Any] | None,
        logs: list[PhaseLog],
        outputs: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Return the phase file content, or the ``no_data`` document (Req. 12.6)."""
        if not logs and not outputs:
            return {
                "status": "no_data",
                "run_id": run.id,
                "phase": phase,
                "termination_cause": cause,
            }
        return {
            "status": "ok",
            "run_id": run.id,
            "phase": phase,
            "attempts": [
                {
                    "attempt": log.attempt,
                    "status": log.status,
                    "started_at": _iso(log.started_at),
                    "ended_at": _iso(log.ended_at),
                    "input_ref": log.input_ref,
                    "entries": log.entries,
                    "output": log.output,
                    "errors": log.errors,
                }
                for log in logs
            ],
            "outputs": outputs,
        }
