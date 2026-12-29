"""GLM-backed, evidence-constrained main RCA agent."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from uuid import uuid4

import structlog
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .anomaly_signals import recovered_errors
from .contracts import ComponentKind, Layer, ModelRuntimeProvenance, NormalizedEvent, RCAReport, Severity
from .correlation import CorrelationGraph
from .event_summary import NOTABLE_HEAD as NOTABLE_HEAD  # re-exported for existing callers
from .event_summary import NOTABLE_TAIL as NOTABLE_TAIL
from .event_summary import VERBATIM_EVENT_LIMIT as VERBATIM_EVENT_LIMIT
from .event_summary import cited_event_ids, summarize_events
from .incident_grouping import CandidateIncident
from .knowledge import RetrievedChunk
from .orchestration import SpecialistWorkflowResult, WorkflowStatus
from .routing import TopologyResolution
from .settings import Settings, SettingsError
from .specialist_runtime import (
    EventLogger,
    JCodeConfigurationError,
    JCodeProviderError,
    JCodeTimeoutError,
    JCodeTransport,
    SpecialistFailureCode,
    SpecialistRuntimeConfig,
    TokenUsage,
    _integer,
    _number,
    _repair_prompt,
    _required,
    complete_with_retries,
    unwrap_code_fence,
)


class MainRcaRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    incident: CandidateIncident
    graph: CorrelationGraph
    workflow: SpecialistWorkflowResult | None = None
    knowledge: tuple[RetrievedChunk, ...] = ()
    topology: TopologyResolution = Field(default_factory=TopologyResolution)
    events: tuple[NormalizedEvent, ...] = ()
    correlation_id: str | None = Field(default=None, min_length=1, max_length=256)


@dataclass(frozen=True, slots=True)
class MainRcaMetadata:
    correlation_id: str
    provider_profile: str
    model: str
    prompt_version: str
    duration_ms: float
    repair_count: int
    usage: TokenUsage
    session_id: str | None


@dataclass(frozen=True, slots=True)
class MainRcaResult:
    report: RCAReport
    metadata: MainRcaMetadata


REPAIR_EXCERPT_CHARACTERS = 2_000
MAX_LOGGED_LOC_CHARACTERS = 120


class MainRcaValidationError(ValueError):
    """A rejected RCA report with safe, content-free issue records (error type and field path only)."""

    def __init__(self, message: str, issues: tuple[dict[str, str], ...]) -> None:
        super().__init__(message)
        self.issues = issues


def _issue(error_type: str, loc: str) -> dict[str, str]:
    return {"type": error_type, "loc": loc[:MAX_LOGGED_LOC_CHARACTERS]}


def _schema_issue(error: Mapping[str, object]) -> dict[str, str]:
    """Error type and field path only; a model-chosen unexpected key is replaced with a fixed placeholder."""
    parts = [str(part) for part in error["loc"]] if isinstance(error["loc"], (list, tuple)) else []
    if error["type"] == "extra_forbidden" and parts:
        parts[-1] = "<unexpected_field>"
    return _issue(str(error["type"]), ".".join(parts))


class MainRcaError(RuntimeError):
    def __init__(self, code: SpecialistFailureCode, message: str) -> None:
        super().__init__(message)
        self.code = code


def load_main_rca_runtime_config(settings: Settings, environ: Mapping[str, str]) -> SpecialistRuntimeConfig:
    """Load GLM/JCode settings while retaining only the credential variable name."""
    api_key_env = environ.get("CLOUDRCA_GLM_API_KEY_ENV", "").strip() or None
    provider_base_url = _required(environ, "CLOUDRCA_GLM_BASE_URL")
    if not provider_base_url.startswith(("http://localhost", "http://127.0.0.1")) and not api_key_env:
        raise SettingsError("Missing required main RCA configuration: CLOUDRCA_GLM_API_KEY_ENV")
    try:
        config = SpecialistRuntimeConfig(
            jcode_binary=settings.jcode_binary,
            provider_profile=_required(environ, "CLOUDRCA_GLM_PROVIDER_PROFILE"),
            provider_base_url=provider_base_url,
            model=_required(environ, "CLOUDRCA_GLM_MODEL"),
            api_key_env=api_key_env,
            timeout_seconds=_number(environ, "CLOUDRCA_MAIN_RCA_TIMEOUT_SECONDS", 60),
            max_events=_integer(environ, "CLOUDRCA_MAIN_RCA_MAX_EVENTS", 100),
            max_prompt_characters=_integer(environ, "CLOUDRCA_MAIN_RCA_MAX_PROMPT_CHARACTERS", 50_000),
            max_repair_attempts=_integer(environ, "CLOUDRCA_MAIN_RCA_MAX_REPAIR_ATTEMPTS", 3),
            max_retries=_integer(environ, "CLOUDRCA_MAIN_RCA_MAX_RETRIES", 2),
            retry_backoff_seconds=_number(environ, "CLOUDRCA_MAIN_RCA_RETRY_BACKOFF_SECONDS", 1.0),
            prompt_version=environ.get("CLOUDRCA_MAIN_RCA_PROMPT_VERSION", "main-rca-v2").strip(),
        )
    except ValidationError as exc:
        raise SettingsError(f"Invalid main RCA configuration: {exc}") from exc
    if config.api_key_env and not environ.get(config.api_key_env, "").strip():
        raise SettingsError(f"Missing provider credential environment variable: {config.api_key_env}")
    return config


def fallback_config(main: SpecialistRuntimeConfig, specialist: SpecialistRuntimeConfig) -> SpecialistRuntimeConfig | None:
    """Run the main agent's limits on the specialists' model, unless both already use the same one."""
    if (main.provider_base_url, main.model) == (specialist.provider_base_url, specialist.model):
        return None
    return main.model_copy(update={
        "provider_profile": specialist.provider_profile,
        "provider_base_url": specialist.provider_base_url,
        "model": specialist.model,
        "api_key_env": specialist.api_key_env,
    })


def _event_ref(node_id: str) -> str:
    return node_id.removeprefix("event:")


MAX_PROMPT_EDGES = 40
EDGE_TYPE_MEANINGS = {
    "topology_candidate": "events within the UTC window on components joined by an observed topology relationship (see topology)",
    "temporal_candidate": "events within the UTC window that share a component identifier",
    "weak_temporal_candidate": "events within the UTC window with only weak shared context",
}


def _compact_graph(graph: CorrelationGraph, max_edges: int = MAX_PROMPT_EDGES, *, include_nodes: bool = True) -> dict[str, object]:
    """The highest-scoring candidate edges, with counts for any omitted.

    Events on one instance share identifiers, so the graph grows quadratically with incident size; listing every
    pair would crowd out the evidence itself. Omitted edges stay valid citations (validation uses the full graph).
    """
    ranked = sorted(graph.edges, key=lambda edge: (-edge.score, edge.source_id, edge.target_id))
    listed = ranked[:max_edges]
    by_type: dict[str, int] = {}
    for edge in graph.edges:
        by_type[edge.edge_type.value] = by_type.get(edge.edge_type.value, 0) + 1
    return {
        "incident_id": graph.incident_id,
        # Nodes repeat each event's ID, layer, and time; they are omitted when INPUT.events lists the events.
        **({"nodes": [item.model_dump(mode="json", exclude={"provenance", "schema_version", "node_id"}) for item in graph.nodes]} if include_nodes else {}),
        "edge_summary": {
            "edge_count": len(graph.edges),
            "listed": len(listed),
            "omitted": len(graph.edges) - len(listed),
            "by_type": dict(sorted(by_type.items())),
            "type_meanings": {name: EDGE_TYPE_MEANINGS[name] for name in sorted(by_type) if name in EDGE_TYPE_MEANINGS},
        },
        "edges": [
            {"source": _event_ref(edge.source_id), "target": _event_ref(edge.target_id), "type": edge.edge_type.value, "score": round(edge.score, 3)}
            for edge in listed
        ],
    }


def _compact_event(event: NormalizedEvent) -> dict[str, object]:
    """One event's facts once: identifiers, message, timing, and provenance, without the raw source record."""
    ids = {name: getattr(event, name) for name in ("service", "host_id", "vm_id", "pod_id", "database_id") if getattr(event, name)}
    attributes = event.metadata.get("source_attributes") or {}
    # Attributes already stated in the message as key=value add nothing; every other attribute is kept.
    extra = {
        key: value
        for key, value in (attributes.items() if isinstance(attributes, dict) else ())
        if not (isinstance(value, (int, float)) and not isinstance(value, bool) and f"{key}={value:g}" in event.message)
    }
    provenance: dict[str, object] = {"kind": event.provenance.kind.value, "record_id": event.provenance.record_id}
    if event.provenance.source != event.source:
        provenance["source"] = event.provenance.source
    compact: dict[str, object] = {
        "event_id": event.event_id,
        "timestamp": event.timestamp.isoformat().replace("+00:00", "Z"),
        "layer": event.layer.value,
        "severity": event.severity.value,
        "source": event.source,
        "message": event.message,
        **ids,
        "record_kind": event.metadata.get("record_kind"),
        "provenance": provenance,
    }
    if extra:
        compact["source_attributes"] = extra
    return compact


def _summarize_events(request: MainRcaRequest) -> tuple[list[dict[str, object]], list[dict[str, object]], dict[str, object]]:
    """Large incidents: distinct warnings/errors stay verbatim; repeats and routine records become value series."""
    cited = set().union(*(cited_event_ids(item.finding) for item in request.incident.findings)) if request.incident.findings else set()
    summarized = summarize_events(request.events, cited=cited)
    return [_compact_event(event) for event in summarized.verbatim], summarized.series, summarized.summary


def _compact_incident(request: MainRcaRequest) -> dict[str, object]:
    """With events supplied, source events become ID references and event facts appear once in ``events``."""
    incident = request.incident.model_dump(mode="json")
    # Pairwise grouping rationales repeat the correlation edges; keep why the incident was grouped, per reason.
    pairs: dict[str, int] = {}
    topology_ids: dict[str, set[str]] = {}
    for rationale in request.incident.rationales:
        pairs[rationale.reason.value] = pairs.get(rationale.reason.value, 0) + 1
        topology_ids.setdefault(rationale.reason.value, set()).update(rationale.topology_relationship_ids)
    incident["rationales"] = [
        {"reason": reason, "event_pairs": count, "topology_relationship_ids": sorted(topology_ids[reason])}
        for reason, count in pairs.items()
    ]
    if request.events:
        # Every source event is listed once in INPUT.events; repeating its ID here would scale the prompt for nothing.
        incident.pop("source_events")
        incident["event_count"] = len(request.incident.source_events)
    return incident


TOPOLOGY_EVIDENCE_LIMIT = 5


def _bounded_evidence(reference_ids: list[str], listed: set[str]) -> dict[str, object]:
    """Up to TOPOLOGY_EVIDENCE_LIMIT supporting IDs (preferring events listed verbatim) plus the full count.

    Every event on one instance supports its runs_on relationship, so the full list grows with the incident.
    """
    if len(reference_ids) <= TOPOLOGY_EVIDENCE_LIMIT:
        return {"evidence_reference_ids": reference_ids}
    preferred = [item for item in reference_ids if item in listed] + [item for item in reference_ids if item not in listed]
    return {"evidence_reference_ids": preferred[:TOPOLOGY_EVIDENCE_LIMIT], "evidence_count": len(reference_ids)}


def _compact_topology(topology: TopologyResolution, listed: set[str] | None = None) -> dict[str, object]:
    """Observed structure with bounded evidence IDs, plus explicitly unavailable relationships."""
    component = lambda item: {"component_id": item.component_id, "kind": item.kind.value, "layer": item.layer.value}  # noqa: E731
    return {
        "relationships": [
            {
                "relationship_id": item.relationship_id,
                "relationship_type": item.relationship_type.value,
                "source": component(item.source),
                "target": component(item.target),
                "provenance_kind": item.provenance.kind.value,
                **_bounded_evidence([reference.reference_id for reference in item.evidence], listed or set()),
            }
            for item in topology.relationships
        ],
        "unavailable": [
            {"source": component(item.source), "target_kind": item.target_kind.value, "relationship_type": item.relationship_type.value, "reason": item.reason}
            for item in topology.unavailable
        ],
    }


def _compact_workflow(workflow: SpecialistWorkflowResult) -> dict[str, object]:
    """Execution outcomes only; evidence-bound specialist findings are already in incident.findings."""
    return {
        "status": workflow.status.value,
        "executions": [
            {"layer": item.layer.value, "specialist": item.specialist, "status": item.status.value, "error_code": item.error_code}
            for item in workflow.executions
        ],
    }


def _excerpt(text: str, limit: int = REPAIR_EXCERPT_CHARACTERS) -> str:
    """Bound text echoed into a repair prompt; the full original context is already resent."""
    return text if len(text) <= limit else f"{text[:limit]}... [truncated {len(text) - limit} characters]"


SPECIALIST_FOR_LAYER = {Layer.DATABASE: "A1", Layer.VM: "A2", Layer.HYPERVISOR: "A3"}
REASONING_RULES = (
    "Cross-layer reasoning rules:",
    "1. Separate the component that REPORTED each error (where it was logged or measured) from the component most "
    "likely RESPONSIBLE for it. Never attribute a failure to the reporting layer by default; for example a database "
    "error may be caused by application behaviour (concurrent writes, long transactions) or by VM/OS resource pressure. "
    "When a service's error says that its call to another service was refused, timed out or got no answer, the caller only "
    "reported it. Follow such calls to the last service that failed and make that one the root_cause_component, written as "
    "the error names it, with kind service and layer application. It may have logged nothing, because a stopped service "
    "cannot log. Keep the caller only when evidence shows its own fault, such as its own connection pool, settings or code. "
    "Cite the error that names the service in the report-level evidence.",
    "2. Weigh application, database, VM/OS, and infrastructure explanations. For each candidate cite supporting and "
    "contradicting evidence; put non-selected candidates in alternative_hypotheses.",
    "3. Temporal overlap and topology do not prove causation. Every causal_chain edge needs evidence that the cause "
    "preceded and plausibly produced the effect (for example slower database operations during resource pressure). "
    "The causal_chain must be acyclic: an effect never leads back to its own cause.",
    "Each causal_chain edge and the report-level evidence must cite at least one actual event ID from INPUT.events; "
    "metric, log, and event are valid evidence kinds when their reference_id is an event ID. Findings and topology "
    "may supplement but cannot replace those event citations.",
    "4. If the evidence cannot distinguish the candidates, say so in uncertainty, lower confidence, and name the "
    "missing telemetry that would distinguish them.",
    "5. Never claim evidence for layers listed in telemetry_coverage.unavailable or with no events.",
    "6. Propose 2 to 5 concrete remediations, ordered by urgency: a mitigate action that stops the impact now, a fix "
    "for the root cause, and a prevent action (configuration, capacity, alerting); add an investigate action naming "
    "the missing telemetry when confidence is not high. Each remediation names its layer, explains in rationale why "
    "the cited evidence calls for it, and cites at least one event ID from INPUT.events. Never invent commands, "
    "settings, or components that the evidence does not mention.",
)


RECOVERED_RULE = (
    "7. recovered_errors lists errors that had cleared: after them the same service and route handled clean_requests "
    "requests without an error, by recovered_at. Such an error did not cause a failure that began after recovered_at, "
    "so never use it as the root cause or a causal_chain cause of one."
)


def telemetry_coverage(request: MainRcaRequest) -> dict[str, object]:
    """Which layers have evidence and specialist analysis, and which cannot be observed at all."""
    counts: dict[str, int] = {layer.value: 0 for layer in Layer}
    for node in request.graph.nodes:
        counts[node.layer.value] += 1
    executions = {item.layer: item for item in request.workflow.executions} if request.workflow else {}
    layers: dict[str, object] = {}
    for layer in Layer:
        present = layer in request.incident.affected_layers
        execution = executions.get(layer)
        layers[layer.value] = {
            "has_evidence": present,
            "event_count": counts[layer.value] if request.graph.nodes else None,
            "specialist": SPECIALIST_FOR_LAYER.get(layer, "none (evidence only)"),
            "specialist_status": execution.status.value if execution else "not_run",
        }
    unavailable = sorted(
        {f"{item.source.kind.value} {item.source.component_id} -> {item.target_kind.value}: {item.reason}" for item in request.topology.unavailable}
    )
    return {"layers": layers, "unavailable": unavailable}


def build_main_rca_prompt(request: MainRcaRequest, prompt_version: str) -> str:
    """Build bounded, canonical context; correlation edges are candidates, not causes."""
    events, series, event_summary = _summarize_events(request)
    recovered = recovered_errors(request.events)
    for listed in events:
        if cleared := recovered.get(str(listed["event_id"])):
            listed["cleared_by"] = cleared.recovered_at.isoformat().replace("+00:00", "Z")
    payload = {
        "incident": _compact_incident(request),
        "events": events,
        "correlation_graph": _compact_graph(request.graph, include_nodes=not request.events),
        "specialist_workflow": _compact_workflow(request.workflow) if request.workflow else None,
        "topology": _compact_topology(request.topology, {str(item["event_id"]) for item in events}),
        **({"event_series": series, "event_summary": event_summary} if event_summary else {}),
        **({"recovered_errors": [
            {"event_id": event_id, "recovered_at": item.recovered_at.isoformat().replace("+00:00", "Z"), "clean_requests": item.clean_requests}
            for event_id, item in recovered.items()
        ]} if recovered else {}),
        "telemetry_coverage": telemetry_coverage(request),
        "knowledge": [
            {"chunk_id": item.chunk.chunk_id, "source": item.chunk.source, "section": item.chunk.section, "text": item.chunk.text}
            for item in request.knowledge
        ],
    }
    return "\n".join((
        f"CLOUDRCA_MAIN_RCA_PROMPT_VERSION={prompt_version}",
        "Correlation edges are candidates only; make causal claims only when cited evidence supports them. "
        "correlation_graph.edges lists the highest-scoring candidates; edge_summary counts any omitted.",
        "Event details are in events (or incident.source_events provenance when events is empty); graph edges and "
        "topology reference events by ID.",
        "For large incidents, event_summary and event_series condense routine records: every value is kept with its "
        "UTC time (offsets_s from first.timestamp; constant states unchanging measures once); cite the series' "
        "first/last/min/max event IDs when a conclusion depends on a series.",
        "topology lists observed structure (what runs on or depends on what) with its supporting evidence; it is not "
        "evidence that one component caused another's failure; evidence_count gives the full support when only some IDs are listed. "
        "topology.unavailable lists relationships that cannot be observed.",
        *REASONING_RULES,
        *((RECOVERED_RULE,) if recovered else ()),
        *(("knowledge holds general reference notes, not facts about this incident. Use them as hints and never cite them as evidence.",)
          if request.knowledge else ()),
        "Every evidence reference must use an ID from INPUT. Disclose partial specialist execution in uncertainty.",
        "When the incident spans more than one layer, alternative_hypotheses and uncertainty are required.",
        "Return exactly one JSON object validating against RCA_REPORT_SCHEMA.",
        f"RCA_REPORT_SCHEMA={json.dumps(RCAReport.model_json_schema(mode='validation'), sort_keys=True, separators=(',', ':'))}",
        f"INPUT={json.dumps(payload, sort_keys=True, separators=(',', ':'))}",
    ))


def _allowed_ids(request: MainRcaRequest) -> set[str]:
    allowed = {item.reference_id for item in request.incident.source_events}
    allowed.update(item.finding_id for item in request.incident.findings)
    allowed.update(item.relationship_id for item in request.topology.relationships)
    for edge in request.graph.edges:
        allowed.update(reference.reference_id for reference in edge.evidence)
        allowed.update(edge.topology_relationship_ids)
    return allowed


def _cyclic_edge_indices(report: RCAReport) -> list[int]:
    """Indices of causal_chain edges that lie on a cycle (the edge's cause is reachable from its effect)."""
    successors: dict[str, set[str]] = {}
    for edge in report.causal_chain:
        successors.setdefault(edge.cause_id, set()).add(edge.effect_id)

    def reachable(start: str, target: str) -> bool:
        seen, pending = {start}, [start]
        while pending:
            node = pending.pop()
            if node == target:
                return True
            for following in successors.get(node, ()):
                if following not in seen:
                    seen.add(following)
                    pending.append(following)
        return False

    return [index for index, edge in enumerate(report.causal_chain) if reachable(edge.effect_id, edge.cause_id)]


def _named_in_cited_error(report: RCAReport, request: MainRcaRequest) -> bool:
    """Whether a cited error of another service names this service. A stopped service has no events of its own."""
    root = report.root_cause_component
    if root.kind is not ComponentKind.SERVICE or root.layer is not Layer.APPLICATION:
        return False
    # The whole name only: "payment" is not "payment-api", but "orders" is in "orders_service_unavailable".
    name = re.compile(rf"(?<![a-z0-9])(?<![a-z0-9][-.]){re.escape(root.component_id)}(?![a-z0-9]|[-.][a-z0-9])", re.IGNORECASE)
    cited = {item.reference_id for item in report.evidence}
    return any(
        event.event_id in cited and event.severity in (Severity.ERROR, Severity.CRITICAL)
        and event.service != root.component_id and name.search(event.message)
        for event in request.events
    )


def validate_main_rca_report(raw: str, request: MainRcaRequest, config: SpecialistRuntimeConfig) -> RCAReport:
    try:
        report = RCAReport.model_validate_json(raw)
    except ValidationError as exc:
        errors = exc.errors(include_input=False, include_url=False)
        issues = tuple(_schema_issue(item) for item in errors)
        raise MainRcaValidationError(json.dumps(errors, default=str, sort_keys=True), issues) from exc
    # Collect every problem, so one repair can fix them all.
    messages: list[str] = []
    issues_found: list[dict[str, str]] = []

    def reject(message: str, issues: tuple[dict[str, str], ...]) -> None:
        messages.append(message)
        issues_found.extend(issues)

    if report.incident_id != request.incident.incident_id:
        reject(
            "report incident_id does not match input incident", (_issue("incident_id_mismatch", "incident_id"),)
        )
    allowed = _allowed_ids(request)
    references = [
        *((f"evidence.{index}", item) for index, item in enumerate(report.evidence)),
        *(
            (f"causal_chain.{edge_index}.evidence.{index}", item)
            for edge_index, edge in enumerate(report.causal_chain)
            for index, item in enumerate(edge.evidence)
        ),
        *(
            (f"alternative_hypotheses.{hypothesis_index}.evidence.{index}", item)
            for hypothesis_index, hypothesis in enumerate(report.alternative_hypotheses)
            for index, item in enumerate(hypothesis.evidence)
        ),
        *(
            (f"remediations.{remediation_index}.evidence.{index}", item)
            for remediation_index, remediation in enumerate(report.remediations)
            for index, item in enumerate(remediation.evidence)
        ),
    ]
    unknown = tuple(
        _issue("unknown_evidence_reference", f"{path}.reference_id") for path, item in references if item.reference_id not in allowed
    )
    if unknown:
        reject("report references evidence outside the supplied context", unknown)
    event_ids = {item.reference_id for item in request.incident.source_events}
    missing_event_evidence = []
    if not any(item.reference_id in event_ids for item in report.evidence):
        missing_event_evidence.append(_issue("missing_event_evidence", "evidence"))
    missing_event_evidence.extend(
        _issue("missing_event_evidence", f"causal_chain.{index}.evidence")
        for index, edge in enumerate(report.causal_chain)
        if not any(item.reference_id in event_ids for item in edge.evidence)
    )
    if missing_event_evidence:
        reject(
            "report-level and causal-chain evidence must cite supplied events", tuple(missing_event_evidence)
        )
    cyclic = _cyclic_edge_indices(report)
    if cyclic:
        reject(
            "causal_chain must be acyclic: an effect cannot lead back to its own cause",
            tuple(_issue("cyclic_causal_chain", f"causal_chain.{index}") for index in cyclic),
        )
    recovered, started = recovered_errors(request.events), {item.event_id: item.timestamp for item in request.events}
    cleared = tuple(
        _issue("recovered_error_as_cause", f"causal_chain.{index}.cause_id")
        for index, edge in enumerate(report.causal_chain)
        if edge.cause_id in recovered and edge.effect_id in started and started[edge.effect_id] >= recovered[edge.cause_id].recovered_at
    )
    if cleared:
        reject(
            "these causal_chain causes are in recovered_errors and had cleared before their effect began: "
            f"{', '.join(sorted({edge.cause_id for edge in report.causal_chain if edge.cause_id in recovered}))}. Remove those "
            "edges and do not name these errors in probable_root_cause; explain the failure from the events at the time it began",
            cleared,
        )
    components = {item.component_id for item in request.incident.affected_components}
    if report.root_cause_component.component_id not in components and not _named_in_cited_error(report, request):
        reject(
            f"root cause component must be one of {', '.join(sorted(components))}, or a service (kind service, layer application) "
            "that another service's error, cited in the report-level evidence, names as the call that failed",
            (_issue("root_cause_component_not_affected", "root_cause_component.component_id"),),
        )
    partial = request.workflow is not None and request.workflow.status is not WorkflowStatus.SUCCESS
    if partial and not report.uncertainty:
        reject(
            "partial specialist execution requires explicit uncertainty", (_issue("missing_uncertainty", "uncertainty"),)
        )
    if len(request.incident.affected_layers) > 1:
        # Cross-layer incidents must show the competing explanations and what remains uncertain.
        gaps: list[dict[str, str]] = []
        if not report.alternative_hypotheses:
            gaps.append(_issue("missing_alternative_hypotheses", "alternative_hypotheses"))
        if not report.uncertainty:
            gaps.append(_issue("missing_uncertainty", "uncertainty"))
        if gaps:
            reject(
                "cross-layer incidents require alternative hypotheses and explicit uncertainty", tuple(gaps)
            )
    if messages:
        raise MainRcaValidationError("; ".join(messages), tuple(issues_found))
    return report.model_copy(
        update={
            "runtime": ModelRuntimeProvenance(
                provider=config.provider_profile,
                model=config.model,
                harness="jcode",
            )
        }
    )


class MainRcaAgent:
    """Use the validated JCode transport for bounded GLM RCA generation."""

    def __init__(
        self,
        config: SpecialistRuntimeConfig,
        transport: JCodeTransport,
        clock: Callable[[], float] = time.perf_counter,
        logger: EventLogger | None = None,
        fallback: SpecialistRuntimeConfig | None = None,
    ) -> None:
        self._config, self._transport, self._clock, self._fallback = config, transport, clock, fallback
        self._logger = logger if logger is not None else structlog.get_logger("cloudrca.main_rca")

    def analyze(self, request: MainRcaRequest) -> MainRcaResult:
        correlation_id, started = request.correlation_id or str(uuid4()), self._clock()
        if self._fallback is None:
            return self._run(request, self._config, correlation_id, started)
        try:
            # JCode already retries a busy provider for over a minute, so one failed call is enough to switch.
            return self._run(request, self._config.model_copy(update={"max_retries": 0}), correlation_id, started)
        except MainRcaError as exc:
            if exc.code not in {SpecialistFailureCode.PROVIDER, SpecialistFailureCode.TIMEOUT}:
                raise
            self._logger.info(
                "main_rca_fallback", correlation_id=correlation_id, reason=exc.code.value,
                model=self._config.model, fallback_model=self._fallback.model,
            )
        return self._run(request, self._fallback, correlation_id, started)

    def _run(
        self, request: MainRcaRequest, config: SpecialistRuntimeConfig, correlation_id: str, started: float
    ) -> MainRcaResult:
        repairs, usage, session_id = 0, TokenUsage(), None
        problems: list[str] = []  # every rejection so far, so fixing one mistake does not bring back another
        prompt = build_main_rca_prompt(request, config.prompt_version)
        if len(prompt) > config.max_prompt_characters:
            raise MainRcaError(SpecialistFailureCode.CONTEXT_LIMIT, "main RCA prompt exceeds configured context limit")
        try:
            with self._transport.session(config, correlation_id) as session:
                current = prompt
                while True:
                    response = complete_with_retries(
                        session,
                        current,
                        config.timeout_seconds,
                        max_retries=config.max_retries,
                        backoff_seconds=config.retry_backoff_seconds,
                    )
                    session_id, usage = response.session_id, usage.plus(response.usage)
                    try:
                        report = validate_main_rca_report(unwrap_code_fence(response.text), request, config)
                        break
                    except ValueError as exc:
                        # Log only issue types, field paths, and sizes: never the prompt, response, or evidence text.
                        issues = exc.issues if isinstance(exc, MainRcaValidationError) else ({"type": "invalid_report", "loc": ""},)
                        self._logger.info(
                            "main_rca_validation_failed",
                            correlation_id=correlation_id,
                            provider_profile=config.provider_profile,
                            model=config.model,
                            attempt=repairs + 1,
                            response_characters=len(response.text),
                            issue_count=len(issues),
                            issues=list(issues[:20]),
                        )
                        if repairs >= config.max_repair_attempts:
                            raise MainRcaError(SpecialistFailureCode.INVALID_OUTPUT, str(exc)) from exc
                        repairs += 1
                        problems.append(_excerpt(str(exc)))
                        current = _repair_prompt(
                            prompt,
                            _excerpt(response.text),
                            " | ".join(problems),
                            config.prompt_version,
                            "RCAReport",
                        )
                        if len(current) > config.max_prompt_characters:
                            self._logger.info(
                                "main_rca_repair_prompt_too_large",
                                correlation_id=correlation_id,
                                prompt_characters=len(prompt),
                                repair_prompt_characters=len(current),
                                max_prompt_characters=config.max_prompt_characters,
                            )
                            raise MainRcaError(SpecialistFailureCode.CONTEXT_LIMIT, "main RCA repair prompt exceeds configured context limit")
        except MainRcaError:
            raise
        except JCodeTimeoutError as exc:
            raise MainRcaError(SpecialistFailureCode.TIMEOUT, str(exc)) from exc
        except JCodeConfigurationError as exc:
            raise MainRcaError(SpecialistFailureCode.CONFIGURATION, str(exc)) from exc
        except JCodeProviderError as exc:
            raise MainRcaError(SpecialistFailureCode.PROVIDER, str(exc)) from exc
        return MainRcaResult(report, MainRcaMetadata(correlation_id, config.provider_profile, config.model, config.prompt_version, max(0, (self._clock() - started) * 1000), repairs, usage, session_id))
