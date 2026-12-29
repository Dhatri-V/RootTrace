"""Production dataset-to-report RCA pipeline executed by the FastAPI analysis job runner."""

from __future__ import annotations

import os
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Protocol, cast
from uuid import uuid4

import structlog
from pydantic import ValidationError

from .anomaly_signals import CHECKS, AnomalySignal, anomaly_signals
from .api import AnalysisResult, ArtifactKind, JobStatus
from .contracts import EvidenceKind, EvidenceReference, Layer, Severity, TimeWindow, TopologyRelationship
from .correlation import CorrelationConfig, CorrelationGraph, CrossLayerCorrelator
from .database_agent import DatabaseAgent
from .deployment_correlation import Lookup, correlate
from .hypervisor_agent import HypervisorAgent
from .incident_grouping import CandidateIncident, GroupingConfig, IncidentGrouper
from .knowledge import RetrievedChunk, SentenceTransformerEmbedder, SqliteKnowledgeRepository
from .main_rca_agent import (
    MainRcaAgent,
    MainRcaError,
    MainRcaMetadata,
    MainRcaRequest,
    MainRcaResult,
    fallback_config,
    load_main_rca_runtime_config,
)
from .normalization import SourceRecord, normalize_batch, read_aiops2025_records
from .orchestration import (
    AnalysisBatch,
    SpecialistAgent,
    SpecialistOrchestrator,
    SpecialistStatus,
    SpecialistWorkflowResult,
    WorkflowStatus,
)
from .reporting import ReportContext, ReportIntegrityError, render_deployments, render_markdown
from .routing import (
    RoutedEvent,
    RoutingConfig,
    RoutingLayer,
    TopologyResolution,
    UnavailableTopology,
    load_routing_config,
    route_and_resolve,
)
from .settings import SettingsError, load_settings
from .source_diff import add_source, safe_text
from .specialist_runtime import (
    JCodeCliTransport,
    SpecialistExecutionMetadata,
    SpecialistFailureCode,
    SpecialistRuntime,
    load_specialist_runtime_config,
)
from .vm_agent import VMAgent

SPECIALIST_LAYERS = frozenset({RoutingLayer.DATABASE, RoutingLayer.VM, RoutingLayer.HYPERVISOR})
DEFINITIVE_LAYERS = SPECIALIST_LAYERS | {RoutingLayer.APPLICATION}
SEVERITY_ORDER = tuple(Severity)

DatasetLoader = Callable[[str], tuple[str, bytes] | None]


class RcaAnalyzer(Protocol):
    def analyze(self, request: MainRcaRequest) -> MainRcaResult:
        """Produce one validated RCA report for a candidate incident."""
        ...


@dataclass(frozen=True, slots=True)
class AnalysisAgents:
    """LLM-backed stages; built per job so configuration errors fail that job, not the API."""

    specialists: Mapping[Layer, SpecialistAgent]
    main_rca: RcaAnalyzer


AgentFactory = Callable[[], AnalysisAgents]


class IncidentOutcome(StrEnum):
    REPORTED = "rca_reported"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    SPECIALIST_FAILED = "specialist_failed"
    RCA_FAILED = "rca_failed"
    NOT_ANALYZED = "not_analyzed"
    NO_ANOMALY = "no_anomaly_detected"


SUCCESSFUL_OUTCOMES = frozenset({IncidentOutcome.REPORTED, IncidentOutcome.INSUFFICIENT_EVIDENCE, IncidentOutcome.NO_ANOMALY})
MAX_ARTIFACT_SIGNALS = 50


@dataclass(frozen=True, slots=True)
class IncidentAnalysis:
    incident: CandidateIncident
    events: tuple[RoutedEvent, ...]
    outcome: IncidentOutcome
    explanation: str
    workflow: SpecialistWorkflowResult | None = None
    graph: CorrelationGraph | None = None
    report: dict[str, object] | None = None
    signals: tuple[AnomalySignal, ...] | None = None
    main_rca: MainRcaMetadata | None = None
    duration_ms: float | None = None


def production_agents(environ: Mapping[str, str] | None = None) -> AnalysisAgents:
    """Build the configured Qwen specialists and GLM main RCA agent from the environment."""
    values = os.environ if environ is None else environ
    settings = load_settings(values)
    transport = JCodeCliTransport()
    specialist_config, main_config = load_specialist_runtime_config(settings, values), load_main_rca_runtime_config(settings, values)
    runtime = SpecialistRuntime(specialist_config, transport)
    use_fallback = values.get("CLOUDRCA_MAIN_RCA_FALLBACK", "on").strip().lower() != "off"
    return AnalysisAgents(
        # Agents return their own analysis models; the orchestrator only serializes ``output``.
        specialists={
            Layer.DATABASE: cast(SpecialistAgent, DatabaseAgent(runtime)),
            Layer.VM: cast(SpecialistAgent, VMAgent(runtime)),
            Layer.HYPERVISOR: cast(SpecialistAgent, HypervisorAgent(runtime)),
        },
        main_rca=MainRcaAgent(
            main_config, transport, fallback=fallback_config(main_config, specialist_config) if use_fallback else None
        ),
    )


def load_dataset_records(filename: str, content: bytes) -> tuple[SourceRecord, ...]:
    """Parse stored dataset bytes with the existing AIOps2025 reader, keeping the upload name as provenance."""
    with tempfile.TemporaryDirectory(prefix="cloudrca-dataset-") as temporary:
        path = Path(temporary) / (Path(filename).name or "dataset")
        path.write_bytes(content)
        return read_aiops2025_records(path, relative_to=temporary)


def _severity(events: tuple[RoutedEvent, ...]) -> Severity:
    return max((item.event.severity for item in events), key=SEVERITY_ORDER.index)


def incident_topology(events: tuple[RoutedEvent, ...]) -> TopologyResolution:
    """Merge an incident's observed relationships; repeated observations of one edge pool their evidence."""
    merged: dict[str, TopologyRelationship] = {}
    for item in events:
        for relationship in item.topology.relationships:
            current = merged.get(relationship.relationship_id)
            if current is None:
                merged[relationship.relationship_id] = relationship
                continue
            evidence = {reference.evidence_id: reference for reference in (*current.evidence, *relationship.evidence)}
            windows = [window for window in (current.validity, relationship.validity) if window is not None]
            validity = TimeWindow(start=min(w.start for w in windows), end=max(w.end for w in windows)) if windows else None
            merged[relationship.relationship_id] = current.model_copy(
                update={"evidence": tuple(sorted(evidence.values(), key=lambda reference: reference.evidence_id)), "validity": validity}
            )
    unavailable: dict[tuple[str, ...], UnavailableTopology] = {}
    for item in events:
        for gap in item.topology.unavailable:
            key = (gap.source.component_id, gap.source.kind.value, gap.target_kind.value, gap.relationship_type.value, gap.reason)
            unavailable.setdefault(key, gap)
    return TopologyResolution(
        relationships=tuple(sorted(merged.values(), key=lambda relationship: relationship.relationship_id)),
        unavailable=tuple(unavailable[key] for key in sorted(unavailable)),
    )


def _usage(metadata: SpecialistExecutionMetadata | MainRcaMetadata | None) -> dict[str, object]:
    """Time and tokens of one agent; None means the value was not reported, never zero."""
    return {
        "model": metadata.model if metadata else None,
        "duration_ms": round(metadata.duration_ms) if metadata else None,
        "input_tokens": metadata.usage.input_tokens if metadata else None,
        "output_tokens": metadata.usage.output_tokens if metadata else None,
    }


def _failed(error: str, artifacts: tuple[tuple[ArtifactKind, dict[str, object]], ...] = ()) -> AnalysisResult:
    return AnalysisResult(status=JobStatus.FAILED, artifacts=artifacts, error=error)


KnowledgeSearch = Callable[[str], tuple[RetrievedChunk, ...]]


class RcaPipeline:
    """Run normalization, routing, specialists, grouping, correlation, main RCA, and reporting for one dataset."""

    def __init__(
        self,
        dataset_loader: DatasetLoader,
        agent_factory: AgentFactory,
        routing_config: RoutingConfig,
        *,
        deployment_lookup: Lookup | None = None,
        source_root: Path | None = None,
        lookback_hours: int = 24,
        grouping_config: GroupingConfig | None = None,
        correlation_config: CorrelationConfig | None = None,
        max_incidents: int = 10,
        knowledge_search: KnowledgeSearch | None = None,
    ) -> None:
        if max_incidents < 1:
            raise ValueError("max_incidents must be at least one")
        if not 1 <= lookback_hours <= 8760:
            raise ValueError("Deployment lookback must be between 1 and 8760 hours")
        self._deployment_lookup = deployment_lookup
        self._source_root = source_root
        self._lookback_hours = lookback_hours
        self._dataset_loader = dataset_loader
        self._agent_factory = agent_factory
        self._routing_config = routing_config
        self._grouper = IncidentGrouper(grouping_config or GroupingConfig())
        self._correlator = CrossLayerCorrelator(correlation_config or CorrelationConfig())
        self._max_incidents = max_incidents
        self._knowledge_search = knowledge_search
        self._logger = structlog.get_logger("cloudrca.pipeline")

    def __call__(self, payload: dict[str, object]) -> AnalysisResult:
        dataset_id = payload.get("dataset_id")
        if not isinstance(dataset_id, str) or not dataset_id:
            return _failed("analysis job does not reference a dataset")
        loaded = self._dataset_loader(dataset_id)
        if loaded is None:
            return _failed("dataset not found")
        filename, content = loaded

        batch = normalize_batch(load_dataset_records(filename, content))
        rejections = Counter(item.reason.value for item in batch.rejected)
        summary: dict[str, object] = {
            "stage": "normalization",
            "dataset_id": dataset_id,
            "normalization": batch.statistics.model_dump(mode="json"),
            "rejection_reasons": dict(sorted(rejections.items())),
        }
        if not batch.events:
            reasons = ", ".join(f"{reason}={count}" for reason, count in sorted(rejections.items())) or "dataset is empty"
            return _failed(f"no supported events after normalization ({reasons})", ((ArtifactKind.RUN, summary),))

        routed = tuple(route_and_resolve(event, self._routing_config) for event in batch.events)
        definitive = tuple(item for item in routed if item.routing.layer in DEFINITIVE_LAYERS)
        summary.update(stage="routing", routing=dict(sorted(Counter(item.routing.layer.value for item in routed).items())))
        event_artifacts = tuple(
            (ArtifactKind.EVENT, {**item.event.model_dump(mode="json"), "routing": item.routing.model_dump(mode="json")})
            for item in routed
        )
        if not definitive:
            return _failed("no events could be routed to a supported layer", ((ArtifactKind.RUN, summary), *event_artifacts))

        candidates = self._grouper.group(definitive).incidents
        by_id = {item.event.event_id: item for item in definitive}
        ranked = sorted(
            candidates,
            key=lambda incident: (
                -SEVERITY_ORDER.index(_severity(tuple(by_id[ref.reference_id] for ref in incident.source_events))),
                incident.time_window.start,
                incident.incident_id,
            ),
        )
        configuration_error: str | None = None
        agents: AnalysisAgents | None = None
        try:
            agents = self._agent_factory()
        except SettingsError as exc:
            configuration_error = f"LLM runtime is not configured: {exc}"

        analyses: list[IncidentAnalysis] = []
        for index, incident in enumerate(ranked):
            events = tuple(by_id[ref.reference_id] for ref in incident.source_events)
            if agents is None:
                analyses.append(IncidentAnalysis(incident, events, IncidentOutcome.NOT_ANALYZED, configuration_error or "not analyzed"))
            elif index >= self._max_incidents:
                analyses.append(
                    IncidentAnalysis(
                        incident, events, IncidentOutcome.NOT_ANALYZED,
                        f"Not analyzed: the per-job limit of {self._max_incidents} incidents was reached.",
                    )
                )
            else:
                started = time.perf_counter()
                analysis = self._analyze(incident, events, agents, dataset_id)
                analyses.append(replace(analysis, duration_ms=(time.perf_counter() - started) * 1000))

        outcomes = Counter(item.outcome.value for item in analyses)
        summary.update(stage="completed", incidents=len(analyses), outcomes=dict(sorted(outcomes.items())))
        status, error = self._status(analyses, configuration_error)
        summary["status"] = status.value
        artifacts = [(ArtifactKind.RUN, summary), *event_artifacts]
        deadline = time.monotonic() + 5
        budget = 10
        for analysis in analyses:
            evidence = correlate((item.event for item in analysis.events), self._deployment_lookup, self._lookback_hours)
            for match in evidence.matches:
                for related in match.errors:
                    related.message = safe_text(related.message)
                if budget:
                    add_source(match, self._source_root, deadline)
                    budget -= 1
            items = self._artifacts(analysis, dataset_id)
            for kind, body in items:
                if kind in (ArtifactKind.INCIDENT, ArtifactKind.REPORT):
                    body["deployment_evidence"] = evidence.model_dump(
                        mode="json", exclude={"matches": {"__all__": {"deployment": {"diff"}}}}
                    )
                if kind == ArtifactKind.REPORT:
                    body["markdown"] = str(body["markdown"]) + render_deployments(evidence)
            artifacts.extend(items)
        self._logger.info("rca_pipeline_completed", dataset_id=dataset_id, status=status.value, outcomes=dict(outcomes))
        return AnalysisResult(status=status, artifacts=tuple(artifacts), error=error)

    def _analyze(
        self, incident: CandidateIncident, events: tuple[RoutedEvent, ...], agents: AnalysisAgents, dataset_id: str
    ) -> IncidentAnalysis:
        trace_id = str(uuid4())
        # A1/A2/A3 receive only their own layers; application evidence has no specialist (A4 is not approved) but
        # always stays in the incident, so the main RCA can weigh it.
        specialist_events = tuple(item for item in events if item.routing.layer in SPECIALIST_LAYERS)
        application_events = tuple(item for item in events if item.routing.layer is RoutingLayer.APPLICATION)
        workflow: SpecialistWorkflowResult | None = None
        if specialist_events:
            batch = AnalysisBatch(
                run_id=str(uuid4()), session_id=dataset_id, incident_id=incident.incident_id, trace_id=trace_id,
                events=specialist_events,
            )
            workflow = SpecialistOrchestrator(agents.specialists).run(batch)
            incident = self._grouper.attach_findings(incident, workflow)
        graph = self._correlator.correlate(incident, events)
        failed_codes = sorted(
            {(item.error_code.value if item.error_code else item.status.value) for item in workflow.executions if item.status is not SpecialistStatus.SUCCESS}
        ) if workflow else []
        if workflow and workflow.status in {WorkflowStatus.FAILED, WorkflowStatus.CANCELLED} and not application_events:
            return IncidentAnalysis(
                incident, events, IncidentOutcome.SPECIALIST_FAILED,
                f"Analysis incomplete: specialist analysis failed ({', '.join(failed_codes)}).", workflow, graph,
            )
        if not incident.findings and not application_events:
            if workflow and workflow.status is WorkflowStatus.PARTIAL:
                return IncidentAnalysis(
                    incident, events, IncidentOutcome.SPECIALIST_FAILED,
                    f"Analysis incomplete: no findings and some specialists failed ({', '.join(failed_codes)}).", workflow, graph,
                )
            layers = ", ".join(sorted(layer.value for layer in incident.affected_layers))
            return IncidentAnalysis(
                incident, events, IncidentOutcome.INSUFFICIENT_EVIDENCE,
                f"Insufficient evidence: specialists reported no anomaly for {len(events)} event(s) on {layers}; "
                "no root cause was inferred.",
                workflow, graph,
            )
        # Application evidence used to send every incident to the main RCA. Without specialist findings, only
        # deterministic anomaly signals (errors, 5xx, saturation, failed checks) justify asking for a root cause:
        # a healthy window ends here instead of forcing the model to explain nothing.
        signals = anomaly_signals(item.event for item in events)
        if not incident.findings and not signals:
            checked = f"Deterministic checks found no anomaly in {len(events)} event(s) ({'; '.join(CHECKS)})"
            if workflow and workflow.status is not WorkflowStatus.SUCCESS:
                return IncidentAnalysis(
                    incident, events, IncidentOutcome.SPECIALIST_FAILED,
                    f"Analysis incomplete: {checked}, but some specialists failed ({', '.join(failed_codes)}).",
                    workflow, graph, signals=signals,
                )
            return IncidentAnalysis(
                incident, events, IncidentOutcome.NO_ANOMALY,
                f"No anomaly detected: {checked}, and specialists reported no findings. No root cause analysis was run.",
                workflow, graph, signals=signals,
            )
        topology = incident_topology(events)
        try:
            result = agents.main_rca.analyze(
                MainRcaRequest(
                    incident=incident, graph=graph, workflow=workflow, topology=topology,
                    events=tuple(item.event for item in events), correlation_id=trace_id, knowledge=self._knowledge(incident, signals),
                )
            )
            finding_references = tuple(
                EvidenceReference(evidence_id=f"evidence-{item.finding_id}", kind=EvidenceKind.FINDING, reference_id=item.finding_id)
                for item in incident.findings
            ) + tuple(
                EvidenceReference(evidence_id=f"evidence-{item.relationship_id}", kind=EvidenceKind.TOPOLOGY, reference_id=item.relationship_id)
                for item in topology.relationships
            )
            context = ReportContext(
                report=result.report, events=tuple(item.event for item in events), graph=graph, evidence=finding_references
            )
            report: dict[str, object] = {**result.report.model_dump(mode="json"), "markdown": render_markdown(context)}
        except MainRcaError as exc:
            authentication_error = (
                f" {exc}" if exc.code is SpecialistFailureCode.CONFIGURATION and str(exc).startswith("Provider authentication failed; check ")
                else ""
            )
            return IncidentAnalysis(
                incident, events, IncidentOutcome.RCA_FAILED,
                f"Analysis incomplete: main RCA failed ({exc.code.value}).{authentication_error}", workflow, graph,
                signals=signals,
            )
        except (ReportIntegrityError, ValidationError):
            return IncidentAnalysis(
                incident, events, IncidentOutcome.RCA_FAILED,
                "Analysis incomplete: the RCA report failed evidence integrity validation.", workflow, graph, signals=signals,
            )
        explanation = str(result.report.uncertainty or "")
        if workflow and workflow.status is not WorkflowStatus.SUCCESS and not explanation:
            explanation = f"Some specialists failed ({', '.join(failed_codes)})."
        return IncidentAnalysis(incident, events, IncidentOutcome.REPORTED, explanation, workflow, graph, report, signals, result.metadata)

    def _knowledge(self, incident: CandidateIncident, signals: tuple[AnomalySignal, ...]) -> tuple[RetrievedChunk, ...]:
        """Reference notes for the problems found; the analysis goes on without them if the search fails."""
        if self._knowledge_search is None:
            return ()
        problems = [str(item.finding.get("error_type", "")) for item in incident.findings] + [item.observed for item in signals]
        try:
            return self._knowledge_search(" ".join(dict.fromkeys(problems))[:2_000])
        except Exception as exc:
            self._logger.warning("knowledge_search_failed", error_type=type(exc).__name__)
            return ()

    @staticmethod
    def _status(analyses: list[IncidentAnalysis], configuration_error: str | None) -> tuple[JobStatus, str | None]:
        if configuration_error:
            return JobStatus.FAILED, configuration_error
        succeeded = sum(item.outcome in SUCCESSFUL_OUTCOMES for item in analyses)
        if succeeded == 0:
            authentication_error = next(
                (item.explanation for item in analyses if "Provider authentication failed; check " in item.explanation),
                None,
            )
            return JobStatus.FAILED, authentication_error or "no incident could be analyzed; see incident analysis outcomes"
        if succeeded < len(analyses):
            return JobStatus.PARTIAL, f"{len(analyses) - succeeded} of {len(analyses)} incidents were not fully analyzed"
        return JobStatus.COMPLETED, None

    @staticmethod
    def _artifacts(analysis: IncidentAnalysis, dataset_id: str) -> list[tuple[ArtifactKind, dict[str, object]]]:
        incident, report = analysis.incident, analysis.report
        layers = sorted(layer.value for layer in incident.affected_layers)
        layer = str(report["root_cause_layer"]) if report else layers[0] if len(layers) == 1 else "cross_layer"
        payload: dict[str, object] = {
            **incident.model_dump(mode="json"),
            "dataset_id": dataset_id,
            "status": "open",
            "severity": _severity(analysis.events).value,
            "timestamp": incident.time_window.start.isoformat(),
            "layer": layer,
            "event_ids": [ref.reference_id for ref in incident.source_events],
            "topology": incident_topology(analysis.events).model_dump(mode="json"),
            "analysis_outcome": analysis.outcome.value,
            "summary": str(report["probable_root_cause"]) if report else analysis.explanation,
            "uncertainty": analysis.explanation or None,
        }
        if analysis.duration_ms is not None:
            payload["duration_ms"] = round(analysis.duration_ms)
        if analysis.outcome in {IncidentOutcome.REPORTED, IncidentOutcome.RCA_FAILED}:
            payload["main_rca_usage"] = _usage(analysis.main_rca)
        if analysis.signals is not None:
            payload["anomaly_signals"] = {
                "count": len(analysis.signals),
                "checks": list(CHECKS),
                "signals": [signal.as_dict() for signal in analysis.signals[:MAX_ARTIFACT_SIGNALS]],
            }
        if analysis.workflow is not None:
            payload["specialist_workflow"] = {
                "status": analysis.workflow.status.value,
                "executions": [
                    {
                        "layer": item.layer.value,
                        "specialist": item.specialist,
                        "status": item.status.value,
                        "attempt_count": item.attempt_count,
                        "error_code": item.error_code.value if item.error_code else None,
                        **_usage(item.metadata),
                    }
                    for item in analysis.workflow.executions
                ],
            }
        if report:
            payload.update(
                {key: report[key] for key in ("timeline", "causal_chain", "confidence", "root_cause_component", "alternative_hypotheses")}
            )
        artifacts: list[tuple[ArtifactKind, dict[str, object]]] = [(ArtifactKind.INCIDENT, payload)]
        for finding in incident.findings:
            body = finding.finding
            artifacts.append(
                (
                    ArtifactKind.FINDING,
                    {
                        "finding_id": finding.finding_id,
                        "incident_id": incident.incident_id,
                        "layer": finding.layer.value,
                        "specialist": finding.specialist,
                        "summary": f"{finding.specialist} {finding.layer.value}: {body.get('error_type', 'finding')}",
                        "severity": body.get("severity"),
                        "finding": body,
                    },
                )
            )
        if analysis.graph is not None:
            artifacts.append((ArtifactKind.GRAPH, analysis.graph.model_dump(mode="json")))
        if report:
            artifacts.append((ArtifactKind.REPORT, report))
        return artifacts


def production_knowledge_search(environ: Mapping[str, str]) -> KnowledgeSearch | None:
    """Search the notes built by ``cloudrca-knowledge-refresh``; off unless a database is configured."""
    configured = environ.get("CLOUDRCA_KNOWLEDGE_DATABASE", "").strip()
    if not configured:
        return None
    if not Path(configured).is_file():
        raise SettingsError(f"CLOUDRCA_KNOWLEDGE_DATABASE not found: {configured}. Run cloudrca-knowledge-refresh first.")
    repository, embedder = SqliteKnowledgeRepository(Path(configured)), SentenceTransformerEmbedder()
    return lambda query: repository.retrieve(query, embedder, limit=3, max_characters=3_000)


def build_production_pipeline(
    dataset_loader: DatasetLoader, environ: Mapping[str, str] | None = None, *, deployment_lookup: Lookup | None = None
) -> RcaPipeline:
    """Assemble the pipeline from environment configuration; LLM agents are created per job."""
    values = os.environ if environ is None else environ
    max_incidents = values.get("CLOUDRCA_PIPELINE_MAX_INCIDENTS", "10").strip()
    try:
        limit = int(max_incidents)
    except ValueError as exc:
        raise SettingsError(f"Invalid integer pipeline configuration: CLOUDRCA_PIPELINE_MAX_INCIDENTS={max_incidents!r}") from exc
    try:
        hours = int(values.get("CLOUDRCA_DEPLOYMENT_LOOKBACK_HOURS", "24"))
    except ValueError as exc:
        raise SettingsError("CLOUDRCA_DEPLOYMENT_LOOKBACK_HOURS must be an integer") from exc
    return RcaPipeline(
        dataset_loader,
        lambda: production_agents(values),
        load_routing_config(values.get("CLOUDRCA_ROUTING_CONFIG", "config/routing/aiops2025.yaml")),
        deployment_lookup=deployment_lookup,
        source_root=Path(values["CLOUDRCA_SOURCE_ROOT"]) if values.get("CLOUDRCA_SOURCE_ROOT") else None,
        lookback_hours=hours,
        max_incidents=limit,
        knowledge_search=production_knowledge_search(values),
    )
