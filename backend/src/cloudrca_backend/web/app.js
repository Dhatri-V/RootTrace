"use strict";
// RootTrace console: a small single-page app over the RootTrace REST API (same origin).

const API = "/api/v1";
const app = document.getElementById("app");
const state = { incidents: null, artifactsByJob: new Map(), analysis: null, poller: null, criticalIncident: null, acknowledgedIncidentIds: null, buzzerPlayed: false };
const ACKNOWLEDGED_INCIDENTS_KEY = "cloudrca-acknowledged-incidents";

const LAYERS = [
  ["application", "Application", "App and API"],
  ["database", "Database", "Queries and pool"],
  ["vm_guest_os", "VM", "CPU, memory, disk"],
  ["host_hypervisor", "Host", "Hypervisor"],
];
const LAYER_NAME = Object.fromEntries(LAYERS.map(([id, name]) => [id, name]));
LAYER_NAME.cross_layer = "Cross-layer";
const OUTCOME = {
  rca_reported: ["ok", "Root cause found"],
  no_anomaly_detected: ["ok", "No problem found"],
  insufficient_evidence: ["warn", "Not enough evidence"],
  rca_failed: ["bad", "Analysis failed"],
  not_analyzed: ["idle", "Not analyzed"],
};
const ICON = {
  ok: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="2"><circle cx="8" cy="8" r="7"/><path d="m5 8.2 2 2 4-4.2"/></svg>',
  bad: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="2"><circle cx="8" cy="8" r="7"/><path d="m5.5 5.5 5 5m0-5-5 5"/></svg>',
  warn: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="2"><path d="M8 1.5 1 14.5h14z"/><path d="M8 6.5v3.5M8 12h.01"/></svg>',
  idle: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="2"><circle cx="8" cy="8" r="7" stroke-dasharray="3 2.5"/></svg>',
  info: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="2"><circle cx="8" cy="8" r="7"/><path d="M8 7v4.5M8 4.5h.01"/></svg>',
};
const EVENT_HASH = /\(?\bevent-[0-9a-f]{12,}\b\)?/g;

// ---------- helpers ----------
const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const tidy = (text) => String(text ?? "").replace(EVENT_HASH, "").replace(/\s{2,}/g, " ").replace(/ ([,.])/g, "$1").trim();
const titleCase = (value) => String(value ?? "").replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());
const layerName = (id) => LAYER_NAME[id] || titleCase(id || "unknown");
function when(value, withDate = true) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return esc(value);
  const time = date.toISOString().slice(11, 16);
  if (!withDate) return time;
  return `${date.toLocaleDateString("en-GB", { day: "2-digit", month: "short", year: "numeric", timeZone: "UTC" })}, ${time}`;
}
function status(kind, text) {
  return `<span class="status ${kind}">${ICON[kind] || ""}${esc(text)}</span>`;
}
function outcomeStatus(outcome) {
  const [kind, text] = OUTCOME[outcome] || ["idle", titleCase(outcome || "unknown")];
  return status(kind, text);
}
const confidence = (value) => (value && typeof value === "object" ? `${titleCase(value.level || "n/a")} (${value.score ?? "n/a"})` : "—");
const summaryOf = (payload) => tidy(payload.summary || payload.probable_root_cause || payload.incident_id || "Incident");

const SPECIALIST_LAYERS = new Set(["database", "vm_guest_os", "host_hypervisor"]);
const clamp01 = (value) => (Number.isFinite(value) ? Math.min(1, Math.max(0, value)) : 0);

function evaluateInvestigation(incident, data, report) {
  const p = incident?.payload || {};
  const fromEvents = (data?.events || []).map((e) => e?.payload?.event_id).filter((id) => id != null && id !== "").map(String);
  const eventIds = new Set(fromEvents.length ? fromEvents : (p.event_ids || []).filter((id) => id != null && id !== "").map(String));
  const citedIds = new Set();
  if (report) {
    const collectRefs = (refs) => {
      for (const ref of Array.isArray(refs) ? refs : []) {
        const refId = ref?.reference_id != null ? String(ref.reference_id) : "";
        if (refId && eventIds.has(refId)) citedIds.add(refId);
      }
    };
    collectRefs(report.evidence);
    for (const edge of Array.isArray(report.causal_chain) ? report.causal_chain : []) collectRefs(edge?.evidence);
    for (const rem of Array.isArray(report.remediations) ? report.remediations : []) collectRefs(rem?.evidence);
  }
  const totalEvents = eventIds.size;
  const citedEvents = citedIds.size;
  const evidenceCoverage = totalEvents > 0 ? clamp01(citedEvents / totalEvents) : 0;

  const rawLayers = Array.isArray(p.affected_layers) && p.affected_layers.length
    ? p.affected_layers
    : (data?.events || []).map((e) => e?.payload?.layer).filter(Boolean);
  const affectedLayers = new Set(rawLayers.map(String));
  const specialistLayers = [...affectedLayers].filter((layer) => SPECIALIST_LAYERS.has(layer));
  const executions = Array.isArray(p.specialist_workflow?.executions) ? p.specialist_workflow.executions : [];
  const succeededLayers = new Set(
    executions
      .filter((exec) => exec && exec.status === "success" && SPECIALIST_LAYERS.has(String(exec.layer)))
      .map((exec) => String(exec.layer)),
  );
  const coveredSpecialists = specialistLayers.filter((layer) => succeededLayers.has(layer)).length;
  const hasAppOnlyLayers = specialistLayers.length === 0 && affectedLayers.has("application");
  const agentsRun = specialistLayers.length > 0
    ? clamp01(coveredSpecialists / specialistLayers.length)
    : (report && hasAppOnlyLayers ? 1 : 0);

  const altCount = report && Array.isArray(report.alternative_hypotheses) ? report.alternative_hypotheses.length : 0;
  const isCrossLayer = affectedLayers.size > 1;
  const alternatives = !report ? 0 : isCrossLayer ? clamp01(altCount / 2) : (altCount >= 1 ? 1 : 0);

  const hasUncertainty = Boolean(report && typeof report.uncertainty === "string" && report.uncertainty.trim());
  const uncertainty = hasUncertainty ? 1 : 0;

  // Equal weights (25 pts each) across four normalized [0, 1] investigation-rigor metrics -> 0..100 overall score.
  const score = report ? Math.round(25 * (evidenceCoverage + agentsRun + alternatives + uncertainty)) : null;

  const metrics = [
    {
      label: "Evidence coverage",
      value: evidenceCoverage,
      detail: `${citedEvents} / ${totalEvents} events (${Math.round(evidenceCoverage * 100)}%)`,
    },
    {
      label: "Agents run",
      value: agentsRun,
      detail: specialistLayers.length > 0
        ? `${coveredSpecialists} / ${specialistLayers.length} specialist layers (${Math.round(agentsRun * 100)}%)`
        : hasAppOnlyLayers
          ? `0 / 0 specialist layers (${Math.round(agentsRun * 100)}%, application evidence-only)`
          : "0 / 0 specialist layers (0%)",
    },
    {
      label: "Alternatives considered",
      value: alternatives,
      detail: `${altCount} alternative${altCount === 1 ? "" : "s"} (${Math.round(alternatives * 100)}%)`,
    },
    {
      label: "Uncertainty stated",
      value: uncertainty,
      detail: `${hasUncertainty ? "Stated" : "Not stated"} (${Math.round(uncertainty * 100)}%)`,
    },
  ];
  if (score !== null) {
    // Allocate integer points via largest remainder so displayed row points always sum to the overall score.
    const raw = metrics.map((m) => 25 * m.value);
    const floors = raw.map(Math.floor);
    const remainder = score - floors.reduce((sum, n) => sum + n, 0);
    raw.map((val, index) => [val - floors[index], index])
      .sort((a, b) => b[0] - a[0] || a[1] - b[1])
      .slice(0, remainder)
      .forEach(([, index]) => { floors[index] += 1; });
    metrics.forEach((m, index) => { m.points = floors[index]; });
  }

  return {
    score,
    hasReport: Boolean(report),
    metrics,
  };
}

function investigationEvaluation(incident, data, report) {
  const result = evaluateInvestigation(incident, data, report);
  const badgeClass = result.score === null ? "" : result.score >= 75 ? " green" : result.score >= 50 ? " amber" : " red";
  const badgeText = result.score === null ? "Not scored (no RCA report)" : `Score: ${result.score} / 100`;
  const rows = result.metrics.map((m) => `<tr>
      <td>${esc(m.label)}</td>
      <td>${esc(m.detail)}</td>
      <td class="nowrap mono">${result.hasReport ? `${m.points} / 25` : "—"}</td>
    </tr>`).join("");
  return container(
    "Investigation Quality Evaluation",
    `<div class="table-wrap"><table><thead><tr><th>Metric</th><th>Measurement</th><th>Points</th></tr></thead><tbody>${rows}</tbody></table></div>`,
    {
      description: "Evidence coverage, specialist layer coverage, alternative hypotheses, and stated uncertainty.",
      actions: `<span class="badge${badgeClass}">${esc(badgeText)}</span>`,
      flush: true,
    },
  );
}
function acknowledgedIncidentIds() {
  if (state.acknowledgedIncidentIds) return state.acknowledgedIncidentIds;
  try {
    const saved = JSON.parse(localStorage.getItem(ACKNOWLEDGED_INCIDENTS_KEY) || "[]");
    state.acknowledgedIncidentIds = new Set(Array.isArray(saved) ? saved.map(String) : []);
  } catch {
    state.acknowledgedIncidentIds = new Set();
  }
  return state.acknowledgedIncidentIds;
}
function updateCriticalAlert(items = state.incidents || []) {
  const alert = document.getElementById("critical-alert");
  if (!alert) return;
  const acknowledged = acknowledgedIncidentIds();
  const incident = items.find((item) => String(item.payload.severity || "").toLowerCase() === "critical" &&
    !acknowledged.has(String(item.payload.incident_id || item.artifact_id)));
  const wasFrozen = Boolean(state.criticalIncident);
  state.criticalIncident = incident || null;
  document.querySelectorAll('a[href="#/analyze"]').forEach((link) => {
    link.setAttribute("aria-disabled", String(Boolean(incident)));
    link.classList.toggle("analysis-frozen", Boolean(incident));
  });
  if (!incident) {
    alert.hidden = true;
    alert.replaceChildren();
  } else {
    const incidentId = incident.payload.incident_id || incident.artifact_id;
    const artifactId = incident.artifact_id || incidentId;
    alert.innerHTML = `<strong>Critical incident: ${esc(summaryOf(incident.payload))}</strong>
      <a class="btn" href="#/incidents/${esc(artifactId)}">Open</a>
      <button class="btn" type="button" data-acknowledge="${esc(incidentId)}">Acknowledge</button>
      <span class="freeze-message">Frozen until the critical incident is acknowledged</span>`;
    alert.hidden = false;
  }
  if (wasFrozen !== Boolean(state.criticalIncident) && location.hash.startsWith("#/analyze")) renderAnalyze();
}
function acknowledgeCriticalIncident(id) {
  const ids = acknowledgedIncidentIds();
  ids.add(String(id));
  try { localStorage.setItem(ACKNOWLEDGED_INCIDENTS_KEY, JSON.stringify([...ids])); } catch { /* the choice remains for this page */ }
  updateCriticalAlert();
}
function playCriticalBeep() {
  const AudioContext = window.AudioContext || window.webkitAudioContext;
  if (!AudioContext) return;
  try {
    const context = new AudioContext();
    const oscillator = context.createOscillator();
    const gain = context.createGain();
    oscillator.frequency.value = 880;
    gain.gain.setValueAtTime(0.0001, context.currentTime);
    gain.gain.exponentialRampToValueAtTime(0.15, context.currentTime + 0.01);
    gain.gain.exponentialRampToValueAtTime(0.0001, context.currentTime + 0.2);
    oscillator.connect(gain);
    gain.connect(context.destination);
    oscillator.addEventListener("ended", () => context.close(), { once: true });
    oscillator.start();
    oscillator.stop(context.currentTime + 0.21);
    if (context.state === "suspended") context.resume().catch(() => {});
  } catch { /* audio is optional when the browser blocks it */ }
}
function isAnalysisFrozen() {
  return Boolean(state.criticalIncident);
}
const REVIEW_KEY_PREFIX = "roottrace-review-";
const isReviewDecision = (value) => value === "accepted" || value === "rejected";
function loadReview(incidentId) {
  if (!incidentId) return {};
  try {
    const raw = localStorage.getItem(`${REVIEW_KEY_PREFIX}${incidentId}`);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return {};
    return Object.fromEntries(Object.entries(parsed).filter(([, value]) => isReviewDecision(value)));
  } catch {
    return {};
  }
}
function saveReview(incidentId, review) {
  if (!incidentId) return;
  try {
    localStorage.setItem(`${REVIEW_KEY_PREFIX}${incidentId}`, JSON.stringify(review));
  } catch { /* localStorage may be unavailable or full */ }
}
function reviewSummaryText(review, altCount) {
  const rootDecision = isReviewDecision(review.root) ? review.root : null;
  let altAccepted = 0;
  let altRejected = 0;
  for (let i = 0; i < altCount; i++) {
    const decision = review[`alt-${i}`];
    if (decision === "accepted") altAccepted++;
    else if (decision === "rejected") altRejected++;
  }
  if (!rootDecision && altAccepted === 0 && altRejected === 0) return "Engineer review: no decisions recorded.";
  const rootPart = rootDecision ? `root cause ${rootDecision}` : "root cause not reviewed";
  if (altCount === 0) return `Engineer review: ${rootPart}.`;
  const noun = altCount === 1 ? "alternative" : "alternatives";
  const altParts = [];
  if (altAccepted > 0) altParts.push(`${altAccepted} of ${altCount} ${noun} accepted`);
  if (altRejected > 0) altParts.push(`${altRejected} of ${altCount} ${noun} rejected`);
  if (!altParts.length) altParts.push(`0 of ${altCount} ${noun} reviewed`);
  return `Engineer review: ${rootPart}, ${altParts.join(", ")}.`;
}
function reviewBadgeHtml(decision) {
  if (decision === "accepted") return '<span class="badge green review-badge">Accepted</span>';
  if (decision === "rejected") return '<span class="badge red review-badge">Rejected</span>';
  return "";
}
function reviewButtonsHtml(key, decision, targetLabel) {
  const decisionButtons = [["accepted", "Accept"], ["rejected", "Reject"]]
    .map(([value, label]) => `<button type="button" class="btn-review" data-review-key="${esc(key)}" data-review-decision="${value}" aria-pressed="${decision === value}" aria-label="${esc(`${label} ${targetLabel}`)}">${label}</button>`)
    .join("");
  const clearButton = `<button type="button" class="btn-review" data-review-key="${esc(key)}" data-review-action="clear" aria-label="${esc(`Clear decision for ${targetLabel}`)}"${decision ? "" : " disabled"}>Clear</button>`;
  return `${decisionButtons}${clearButton}`;
}

async function api(path, options) {
  const response = await fetch(`${API}${path}`, options);
  if (!response.ok) {
    let detail = `${response.status} ${response.statusText}`;
    try { detail = (await response.json()).detail || detail; } catch { /* keep the status line */ }
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  return response.json();
}
async function allIncidents(force = false) {
  if (state.incidents && !force) {
    updateCriticalAlert();
    return state.incidents;
  }
  const items = [];
  for (;;) {
    const page = await api(`/incidents?offset=${items.length}&limit=50`);
    items.push(...page.items);
    if (!page.items.length || items.length >= page.total) break;
  }
  items.sort((a, b) => String(b.payload.timestamp || "").localeCompare(String(a.payload.timestamp || "")));
  state.incidents = items;
  updateCriticalAlert(items);
  return items;
}
async function jobArtifacts(jobId) {
  if (!state.artifactsByJob.has(jobId)) state.artifactsByJob.set(jobId, await api(`/analysis-jobs/${jobId}/artifacts`));
  return state.artifactsByJob.get(jobId);
}
function scoped(incident, artifacts) {
  const id = incident.payload.incident_id;
  const eventIds = new Set((incident.payload.event_ids || []).map(String));
  const own = (kind) => artifacts.filter((a) => a.kind === kind && id && a.payload.incident_id === id);
  return {
    report: own("report")[0] || null,
    graph: own("graph")[0] || null,
    findings: own("finding"),
    events: artifacts.filter((a) => a.kind === "event" && eventIds.has(String(a.payload.event_id)))
      .sort((a, b) => String(a.payload.timestamp).localeCompare(String(b.payload.timestamp))),
    run: (artifacts.find((a) => a.kind === "run") || {}).payload || {},
  };
}
function container(title, body, { description = "", counter = "", actions = "", flush = false } = {}) {
  return `<section class="container"><div class="container-head"><div><h2>${esc(title)}${counter !== "" ? ` <span class="counter">(${esc(counter)})</span>` : ""}</h2>${description ? `<p>${description}</p>` : ""}</div>${actions}</div>${flush ? body : `<div class="container-body">${body}</div>`}</section>`;
}
function pageHead(crumbs, title, description = "", actions = "") {
  const trail = crumbs.map(([label, href]) => (href ? `<a href="${href}">${esc(label)}</a>` : `<span>${esc(label)}</span>`)).join('<span class="sep">›</span>');
  return `<div class="crumbs">${trail}</div><div class="page-head"><div><h1>${esc(title)}</h1>${description ? `<p>${description}</p>` : ""}</div><div class="actions">${actions}</div></div>`;
}
const loading = () => `<div class="container"><div class="empty"><span class="status info"><span class="spinner"></span>Loading…</span></div></div>`;
const failure = (error) => `<div class="alert bad">${ICON.bad}<div><b>Could not load data from the RootTrace API.</b>${esc(error.message || error)}</div></div>`;

// ---------- incident map ----------
const MAP_ICON = {
  application: "M-9 -6h18v12h-18z M-9 -2h18",
  database: "M-8 -6a8 3 0 1 0 16 0a8 3 0 1 0 -16 0 M-8 -6v12a8 3 0 0 0 16 0v-12 M-8 0a8 3 0 0 0 16 0",
  vm_guest_os: "M-9 -7h18v11h-18z M-4 8h8 M0 4v4",
  host_hypervisor: "M-9 -7h18v5h-18z M-9 2h18v5h-18z",
};
function incidentMap(payload, report) {
  const affected = new Set(Array.isArray(payload.affected_layers) ? payload.affected_layers : [payload.layer]);
  const root = report ? report.root_cause_layer : "";
  const parts = LAYERS.map(([id, name, detail], index) => {
    const x = 8 + index * 188;
    const kind = id === root ? "root" : affected.has(id) ? "hit" : "idle";
    const color = { root: "var(--bad)", hit: "var(--warn)", idle: "var(--idle)" }[kind];
    const fill = { root: "var(--bad-soft)", hit: "var(--warn-soft)", idle: "var(--panel)" }[kind];
    const label = { root: "Root cause", hit: "Affected", idle: "No data" }[kind];
    const arrow = index ? `<path d="M${x - 26} 54h16m-5 -4 5 4-5 4" style="fill:none;stroke:var(--idle);stroke-width:1.5"/>` : "";
    return `${arrow}<rect x="${x}" y="10" width="164" height="88" rx="10" style="fill:${fill};stroke:${color};stroke-width:${kind === "root" ? 2.5 : 1.5}"${kind === "idle" ? ' stroke-dasharray="5 4"' : ""}/>
      <g transform="translate(${x + 26} 42) scale(1.15)" style="fill:none;stroke:${color};stroke-width:1.7" stroke-linecap="round" stroke-linejoin="round"><path d="${MAP_ICON[id]}"/></g>
      <text x="${x + 48}" y="39" font-size="15" font-weight="700" style="fill:var(--ink)">${name}</text>
      <text x="${x + 48}" y="57" font-size="12" style="fill:var(--muted)">${detail}</text>
      <text x="${x + 16}" y="86" font-size="12" font-weight="700" style="fill:${color}">${label}</text>`;
  }).join("");
  const legend = '<div class="legend"><span><i style="background:var(--bad)"></i>Root cause</span><span><i style="background:var(--warn)"></i>Affected</span><span><i style="background:var(--panel);border:1px dashed var(--idle)"></i>No data</span></div>';
  return container("Incident map", `<div class="map"><svg viewBox="0 0 760 108" role="img" aria-label="Stack from application to host; root cause layer: ${esc(layerName(root))}">${parts}</svg></div>`,
    { description: "Where the problem started and which layers it reached.", actions: legend });
}

// ---------- failure graph (the saved correlation graph with the report's causal chain on top) ----------
const GRAPH_MAX_EDGES = 30;
function graphView(graph, report, events) {
  const byId = new Map(events.map((e) => [String(e.payload.event_id), e.payload]));
  const known = new Map((graph?.nodes || []).map((n) => [n.node_id, n]));
  const order = (a, b) => String(a.timestamp).localeCompare(String(b.timestamp)) || String(a.event_id).localeCompare(String(b.event_id));
  const nodeOf = new Map([...known.values()].map((n) => [String(n.event_id), n]));
  // Each causal step cites its events; joining them in time order draws the path the report describes.
  const causal = new Map();
  for (const step of report?.causal_chain || []) {
    const cited = [...new Set((step.evidence || []).map((ref) => nodeOf.get(String(ref.reference_id))).filter(Boolean))].sort(order);
    cited.slice(1).forEach((node, i) => causal.set(`${cited[i].node_id}|${node.node_id}`, tidy(step.summary)));
  }
  const links = (graph?.edges || []).filter((e) => known.has(e.source_id) && known.has(e.target_id)).sort((a, b) => b.score - a.score);
  const scores = new Map(links.map((e) => [`${e.source_id}|${e.target_id}`, e.score]));
  const shownLinks = links.slice(0, GRAPH_MAX_EDGES);
  const used = new Set([...causal.keys()].flatMap((key) => key.split("|")).concat(shownLinks.flatMap((e) => [e.source_id, e.target_id])));
  const nodes = (used.size ? [...known.values()].filter((n) => used.has(n.node_id)) : [...known.values()].slice(0, GRAPH_MAX_EDGES)).sort(order);
  return { nodes, links: shownLinks, totalLinks: links.length, totalNodes: known.size, causal, scores, byId };
}
function failureGraph(data, report) {
  const view = graphView(data.graph?.payload, report, data.events);
  if (!view.nodes.length) return '<div class="empty"><b>No graph saved</b>This incident has no linked events to draw.</div>';
  const lanes = LAYERS.map(([id]) => id).filter((id) => view.nodes.some((n) => n.layer === id));
  const left = 104, gap = 78, laneHeight = 104, top = 62;
  const width = Math.max(720, left + view.nodes.length * gap), height = top + lanes.length * laneHeight - 30;
  const at = new Map(view.nodes.map((n, i) => [n.node_id, { x: left + 30 + i * ((width - left - 60) / Math.max(1, view.nodes.length - 1)), y: top + lanes.indexOf(n.layer) * laneHeight, i }]));
  const inChain = new Set([...view.causal.keys()].flatMap((key) => key.split("|")));
  const curve = (a, b) => (a.y !== b.y ? `M${a.x} ${a.y}C${(a.x + b.x) / 2} ${a.y} ${(a.x + b.x) / 2} ${b.y} ${b.x} ${b.y}`
    : `M${a.x} ${a.y}Q${(a.x + b.x) / 2} ${a.y - (Math.abs(a.i - b.i) > 1 ? Math.min(44, 12 * Math.abs(a.i - b.i)) : 0)} ${b.x} ${b.y}`);
  const score = (value) => `${Math.round(value * 100)}%`;
  const laneArt = lanes.map((id, i) => `<rect x="0" y="${top + i * laneHeight - 48}" width="${width}" height="92" rx="8" style="fill:var(--head-bg)"/><text x="14" y="${top + i * laneHeight + 5}" font-size="14" font-weight="700" style="fill:var(--ink)">${esc(layerName(id))}</text>`).join("");
  const weak = view.links.filter((e) => !view.causal.has(`${e.source_id}|${e.target_id}`)).map((e) => `<path d="${curve(at.get(e.source_id), at.get(e.target_id))}" style="fill:none;stroke:var(--idle);stroke-width:${(0.5 + e.score * 1.5).toFixed(1)};opacity:.45"><title>Possible link, score ${score(e.score)}</title></path>`).join("");
  const strong = [...view.causal].map(([key, summary]) => {
    const [a, b] = key.split("|").map((id) => at.get(id));
    const value = view.scores.get(key);
    return `<path d="${curve(a, b)}" marker-end="url(#cause-arrow)" style="fill:none;stroke:var(--bad);stroke-width:3"><title>${esc(summary)}${value === undefined ? "" : ` (link score ${score(value)})`}</title></path>`;
  }).join("");
  const dots = view.nodes.map((n) => {
    const { x, y, i } = at.get(n.node_id), hot = inChain.has(n.node_id);
    return `<g><title>${esc(tidy(view.byId.get(String(n.event_id))?.message || n.event_id))}</title><circle cx="${x}" cy="${y}" r="14" style="fill:${hot ? "var(--bad)" : "var(--panel)"};stroke:${hot ? "var(--bad)" : "var(--idle)"};stroke-width:2"/><text x="${x}" y="${y + 4.5}" text-anchor="middle" font-size="12" font-weight="700" style="fill:${hot ? "var(--panel)" : "var(--ink)"}">${i + 1}</text><text x="${x}" y="${y + 32}" text-anchor="middle" font-size="11" style="fill:var(--muted)">${esc(new Date(n.timestamp).toISOString().slice(11, 19))}</text></g>`;
  }).join("");
  const rows = view.nodes.map((n, i) => `<tr><td class="mono">${i + 1}</td><td class="nowrap">${esc(layerName(n.layer))}</td><td>${esc(tidy(view.byId.get(String(n.event_id))?.message || n.event_id))}</td><td class="nowrap">${inChain.has(n.node_id) ? '<span class="badge red">Yes</span>' : "—"}</td></tr>`).join("");
  const hidden = [view.links.length < view.totalLinks ? `the strongest ${view.links.length} of ${view.totalLinks} links` : "", view.nodes.length < view.totalNodes ? `${view.nodes.length} of ${view.totalNodes} events` : ""].filter(Boolean).join(" and ");
  return `<p class="muted" style="margin-top:0">Read from left to right, in time order. ${view.causal.size ? "The red path is how the report says the failure spread." : "The report has no causal path to highlight."} Grey lines only show that events may be related, not that one caused the other.${hidden ? ` Showing ${hidden}.` : ""}</p>
    <div class="table-wrap" tabindex="0" role="region" aria-label="Failure graph, scrolls sideways"><svg viewBox="0 0 ${width} ${height}" width="${width}" height="${height}" role="img" aria-label="Failure graph of ${plural(view.nodes.length, "event")}; the table below lists them"><defs><marker id="cause-arrow" viewBox="0 0 10 10" refX="17" refY="5" markerWidth="4.5" markerHeight="4.5" orient="auto"><path d="M0 0 10 5 0 10z" style="fill:var(--bad)"/></marker></defs>${laneArt}${weak}${strong}${dots}</svg></div>
    <div class="table-wrap" style="border:1px solid var(--line);border-radius:8px;margin-top:16px"><table><thead><tr><th>No.</th><th>Layer</th><th>What happened</th><th>On the red path</th></tr></thead><tbody>${rows}</tbody></table></div>`;
}

// ---------- agent walkthrough (built only from saved run data) ----------
function walkthrough(incident, data) {
  const steps = [];
  const counts = data.run.normalization || {};
  steps.push(["Read and clean the data", counts.input !== undefined ? "done" : "skipped",
    counts.input !== undefined ? [`${counts.input} records read: ${counts.accepted ?? 0} kept, ${counts.rejected ?? 0} rejected, ${counts.duplicates ?? 0} duplicates skipped.`] : ["No run summary was saved."]]);
  const routing = data.run.routing || {};
  steps.push(["Route each event to a layer", Object.keys(routing).length ? "done" : "skipped",
    [Object.entries(routing).map(([layer, n]) => `${layerName(layer)} ${n}`).join(", ") || "No routing summary was saved."]]);
  const window = incident.payload.time_window || {};
  const signals = (incident.payload.anomaly_signals || {}).count;
  steps.push(["Group events into an incident", "done", [
    `${(incident.payload.event_ids || []).length} related events between ${when(window.start)} and ${when(window.end, false)} UTC.`,
    ...(signals !== undefined ? [`${signals} warning signs found (errors, CPU at or above 90%, saturation).`] : []),
  ]]);
  const executions = Object.fromEntries(((incident.payload.specialist_workflow || {}).executions || []).map((e) => [e.specialist, e]));
  for (const [code, layer, name] of [["A1", "database", "Database agent"], ["A2", "vm_guest_os", "VM agent"], ["A3", "host_hypervisor", "Hypervisor agent"]]) {
    const run = executions[code];
    if (!run) { steps.push([`${name} (${code})`, "skipped", [`Not run: no ${layerName(layer)} data in this incident.`]]); continue; }
    const lines = [`Finished with status ${titleCase(run.status)} after ${run.attempt_count ?? 1} attempt(s).`, ...usageLine(run)];
    for (const finding of data.findings.filter((f) => f.payload.specialist === code)) {
      const detail = finding.payload.finding || {};
      lines.push(`Found ${titleCase(detail.error_type || "an issue")}, confidence ${confidence(detail.confidence)}.`);
      for (const obs of (detail.observations || []).slice(0, 2)) lines.push(`Saw: ${tidy(obs.statement)}`);
    }
    steps.push([`${name} (${code})`, run.status === "success" ? "done" : "failed", lines]);
  }
  const edges = (data.graph && data.graph.payload.edges) || [];
  steps.push(["Correlate across layers", data.graph ? "done" : "skipped",
    [data.graph ? `${(data.graph.payload.nodes || []).length} events linked by ${edges.length} possible cause-and-effect links.` : "No correlation graph was saved."]]);
  const report = data.report && data.report.payload;
  if (!report) {
    steps.push(["Main RCA agent", "skipped", [`No report: the outcome was ${OUTCOME[incident.payload.analysis_outcome]?.[1] || "unknown"}.`]]);
  } else {
    steps.push(["Main RCA agent", "done", [
      ...(report.runtime && report.runtime.model ? [`Model: ${report.runtime.model}.`] : []),
      ...usageLine(incident.payload.main_rca_usage),
      `Named the root cause with confidence ${confidence(report.confidence)} and proposed ${(report.remediations || []).length} fixes.`,
      "Every claim cites log lines from the input; an answer that cites an unknown line is rejected.",
    ]]);
  }
  const label = { done: "Done", skipped: "Skipped", failed: "Failed" };
  return `<ol class="steps">${steps.map(([title, kind, lines], i) => `<li><span class="dot ${kind}">${i + 1}</span><div><h3>${esc(title)} ${status(kind === "done" ? "ok" : kind === "failed" ? "bad" : "idle", label[kind])}</h3><ul>${lines.map((l) => `<li>${esc(l)}</li>`).join("")}</ul></div></li>`).join("")}</ol>`;
}

const plural = (n, word) => `${n} ${n === 1 ? word : `${word}s`}`;
function parseUtcMs(value) {
  if (value instanceof Date) return value.getTime();
  if (typeof value === "string" && value.trim()) return Date.parse(value);
  return Number.NaN;
}
function duration(ms) {
  if (!Number.isFinite(ms)) return "Not recorded";
  const seconds = Math.round(ms / 1000);
  return ms < 1000 ? "Under 1s" : seconds < 60 ? `${seconds}s` : `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
}
// Tokens the providers reported. A missing count is said out loud, never shown as zero.
function tokenText(usages) {
  if (!usages.length || usages.every((u) => u.input_tokens === undefined && u.output_tokens === undefined)) return "Not recorded";
  const sum = (key) => usages.reduce((total, u) => total + (Number.isFinite(u[key]) ? u[key] : 0), 0);
  const counts = usages.flatMap((u) => [u.input_tokens, u.output_tokens]);
  if (!counts.some(Number.isFinite)) return "Not reported";
  return `${counts.every(Number.isFinite) ? "" : "At least "}${sum("input_tokens").toLocaleString("en")} in, ${sum("output_tokens").toLocaleString("en")} out`;
}
const agentUsages = (p) => [...(p.specialist_workflow?.executions || []), ...(p.main_rca_usage ? [p.main_rca_usage] : [])];
const usageLine = (u) => (u && Number.isFinite(u.duration_ms) ? [`Time: ${duration(u.duration_ms)}. Tokens: ${tokenText([u])}.`] : []);
function incidentImpact(p, events, win) {
  let criticalCount = 0;
  let errorCount = 0;
  for (const e of Array.isArray(events) ? events : []) {
    const sev = String(e?.payload?.severity ?? "").trim().toLowerCase();
    if (sev === "critical") criticalCount += 1;
    else if (sev === "error") errorCount += 1;
  }
  const errors = criticalCount + errorCount;
  const startMs = parseUtcMs(win?.start);
  const endMs = parseUtcMs(win?.end);
  const rawMinutes = Number.isFinite(startMs) && Number.isFinite(endMs) && endMs >= startMs
    ? Math.round((endMs - startMs) / 60000)
    : null;
  const durationMinutes = rawMinutes !== null && Number.isFinite(rawMinutes) ? rawMinutes : null;
  const layersAffected = Array.isArray(p?.affected_layers) ? p.affected_layers.length : 0;
  const level = criticalCount > 0 || layersAffected >= 3 ? "HIGH" : errorCount > 0 ? "MEDIUM" : "LOW";
  const badgeClass = level === "HIGH" ? "badge red" : level === "MEDIUM" ? "badge amber" : "badge";
  const durationText = durationMinutes !== null ? `over ${plural(durationMinutes, "minute")}` : "over an unknown duration";
  return {
    level,
    badgeClass,
    errors,
    durationMinutes,
    layersAffected,
    sentence: `${plural(errors, "error")} ${durationText} across ${plural(layersAffected, "layer")}.`,
  };
}
// ---------- pages ----------
function incidentTable(items, { limit } = {}) {
  if (!items.length) return `<div class="empty"><b>No incidents yet</b>Run an analysis to see incidents here. <a href="#/analyze">Run analysis</a></div>`;
  const rows = (limit ? items.slice(0, limit) : items).map((item) => `<tr class="clickable" data-href="#/incidents/${esc(item.artifact_id)}">
      <td><a href="#/incidents/${esc(item.artifact_id)}">${esc(summaryOf(item.payload))}</a></td>
      <td>${outcomeStatus(item.payload.analysis_outcome)}</td>
      <td class="nowrap">${esc(layerName(item.payload.layer))}</td>
      <td class="nowrap">${esc(titleCase(item.payload.severity || "unknown"))}</td>
      <td class="nowrap mono">${when(item.payload.timestamp)}</td></tr>`).join("");
  return `<div class="table-wrap"><table><thead><tr><th>Incident</th><th>Analysis</th><th>Layer</th><th>Severity</th><th>Started (UTC)</th></tr></thead><tbody>${rows}</tbody></table></div>`;
}

async function renderDashboard() {
  app.innerHTML = pageHead([["RootTrace", "#/"], ["Dashboard"]], "Dashboard", "Incidents RootTrace has analyzed and the latest root cause it found.",
    `${EXAMPLE_LINK}<a class="btn primary" href="#/analyze">Run analysis</a>`) + loading();
  const items = await allIncidents(true);
  const found = items.filter((i) => i.payload.analysis_outcome === "rca_reported");
  const failed = items.filter((i) => i.payload.analysis_outcome === "rca_failed");
  const metric = (label, value, hint, small = false) => `<section class="container metric"><div class="label">${label}</div><div class="value${small ? " small" : ""}">${value}</div><div class="hint">${hint}</div></section>`;
  let spotlight = "";
  if (found.length) {
    const latest = found[0];
    const data = scoped(latest, await jobArtifacts(latest.job_id));
    const report = data.report ? data.report.payload : null;
    if (report) {
      const fixes = (report.remediations || []).slice(0, 3).map((f) => `<li><span class="badge blue">${esc(titleCase(f.kind))}</span> ${esc(tidy(f.action))}</li>`).join("");
      spotlight = incidentMap(latest.payload, report) + container("Latest root cause",
        `<div class="root"><div class="k">Probable root cause · confidence ${esc(confidence(report.confidence))}</div><p>${esc(tidy(report.probable_root_cause))}</p></div>
         ${fixes ? `<h3 style="margin:16px 0 8px;font-size:15px">Top suggested fixes</h3><ul class="plain">${fixes}</ul>` : ""}`,
        { description: `${esc(when(latest.payload.timestamp))} UTC`, actions: `<a class="btn" href="#/incidents/${esc(latest.artifact_id)}">View details</a>` });
    }
  }
  app.innerHTML = pageHead([["RootTrace", "#/"], ["Dashboard"]], "Dashboard", "Incidents RootTrace has analyzed and the latest root cause it found.",
    `${EXAMPLE_LINK}<a class="btn primary" href="#/analyze">Run analysis</a>`) +
    `<div class="grid cols-4" style="margin-bottom:20px">${metric("Incidents", items.length, "All analyzed incidents")}${metric("Root cause found", found.length, "With an evidence-backed report")}${metric("Analysis failed", failed.length, "Retry from Run analysis")}${metric("Latest incident", items.length ? when(items[0].payload.timestamp) : "None", "UTC", true)}</div>` +
    spotlight + container("Recent incidents", incidentTable(items, { limit: 8 }), { counter: items.length, flush: true, actions: '<a class="btn" href="#/incidents">View all</a>' });
}

async function renderIncidents() {
  const head = pageHead([["RootTrace", "#/"], ["Incidents"]], "Incidents", "Every incident RootTrace has grouped from your logs and metrics.");
  app.innerHTML = head + loading();
  const items = await allIncidents(true);
  const options = (values, label) => `<option value="">${label}</option>` + values.map(([v, t]) => `<option value="${v}">${esc(t)}</option>`).join("");
  app.innerHTML = head + `<section class="container"><div class="container-head"><div><h2>Incidents <span class="counter" id="count">(${items.length})</span></h2></div></div>
    <div class="filters"><input id="q" type="search" placeholder="Find incidents" aria-label="Find incidents">
    <select id="outcome" aria-label="Analysis outcome">${options(Object.entries(OUTCOME).map(([k, [, t]]) => [k, t]), "Any analysis outcome")}</select>
    <select id="layer" aria-label="Layer">${options([...LAYERS.map(([id, name]) => [id, name]), ["cross_layer", "Cross-layer"]], "Any layer")}</select></div>
    <div id="rows"></div></section>`;
  const draw = () => {
    const q = document.getElementById("q").value.toLowerCase();
    const outcome = document.getElementById("outcome").value;
    const layer = document.getElementById("layer").value;
    const shown = items.filter((i) => (!q || summaryOf(i.payload).toLowerCase().includes(q)) && (!outcome || i.payload.analysis_outcome === outcome) && (!layer || i.payload.layer === layer));
    document.getElementById("count").textContent = `(${shown.length})`;
    document.getElementById("rows").innerHTML = shown.length ? incidentTable(shown) : '<div class="empty"><b>No matches</b>Clear the filters to see every incident.</div>';
  };
  ["q", "outcome", "layer"].forEach((id) => document.getElementById(id).addEventListener("input", draw));
  draw();
}


// A saved real analysis, so the console can be explored with no API keys and no AI call.
const EXAMPLE_LINK = '<a class="btn" href="#/incidents/example">Open example</a>';
async function loadExample() {
  const response = await fetch("example.json");
  if (!response.ok) throw new Error(`The saved example could not be loaded (${response.status}).`);
  return response.json();
}

async function renderIncident(id) {
  app.innerHTML = pageHead([["RootTrace", "#/"], ["Incidents", "#/incidents"], ["Incident"]], "Incident") + loading();
  const example = id === "example" ? await loadExample() : null;
  const incident = example ? example.incident : await api(`/incidents/${encodeURIComponent(id)}`);
  const data = scoped(incident, example ? example.artifacts : await jobArtifacts(incident.job_id));
  const p = incident.payload;
  const report = data.report ? data.report.payload : null;
  const components = [...new Set((p.affected_components || []).map((c) => c.component_id))];
  const title = report && components.length ? `Incident on ${components.slice(0, 3).join(", ")}` : summaryOf(p);
  const download = report ? `<button class="btn" data-download="json">Download JSON</button>${report.markdown ? '<button class="btn" data-download="md">Download Markdown</button>' : ""}` : "";
  const replay = p.dataset_id ? '<button class="btn" id="replay">Replay analysis</button>' : "";
  const win = p.time_window || {};
  const impact = incidentImpact(p, data.events, win);
  const kv = [
    ["Analysis", outcomeStatus(p.analysis_outcome)], ["Severity", esc(titleCase(p.severity || "unknown"))],
    ["Started (UTC)", `<span class="mono">${when(win.start || p.timestamp)}</span>`], ["Ended (UTC)", `<span class="mono">${when(win.end)}</span>`],
    ["Root cause layer", report ? `<span class="badge red">${esc(layerName(report.root_cause_layer))}</span>` : "—"],
    ["Root cause component", report ? `<span class="mono">${esc(report.root_cause_component?.component_id || "—")}</span>` : "—"],
    ["Confidence", esc(report ? confidence(report.confidence) : "—")], ["Model", esc(report?.runtime?.model || "—")],
    ["Analysis time", esc(duration(p.duration_ms))], ["AI tokens used", esc(tokenText(agentUsages(p)))],
  ].map(([k, v]) => `<div><div class="k">${k}</div><div class="v">${v}</div></div>`).join("");
  const impactKv = [
    ["Impact level", `<span class="${impact.badgeClass}">${esc(impact.level)}</span>`],
    ["Errors", `<span class="mono">${impact.errors}</span>`],
    ["Duration", impact.durationMinutes === null ? "—" : `<span class="mono">${esc(plural(impact.durationMinutes, "minute"))}</span>`],
    ["Layers affected", `<span class="mono">${impact.layersAffected}</span>`],
  ].map(([k, v]) => `<div><div class="k">${k}</div><div class="v">${v}</div></div>`).join("");

  const reviewId = incident.artifact_id || p.incident_id || id;
  const review = loadReview(reviewId);
  const alternatives = report?.alternative_hypotheses || [];
  const renderCausePanel = () => {
    if (!report) {
      return `<div class="alert info">${ICON.info}<div><b>No root cause report for this incident.</b>${esc(tidy(p.uncertainty || "The analysis did not produce a report."))}</div></div>`;
    }
    const rootDecision = isReviewDecision(review.root) ? review.root : null;
    return `<div class="stack">
        <div class="review-summary" id="review-summary" aria-live="polite">${esc(reviewSummaryText(review, alternatives.length))}</div>
        <div class="root" data-hypothesis="root">
          <div class="hypothesis-head"><div class="k">Probable root cause (hypothesis)</div><span data-review-badge>${reviewBadgeHtml(rootDecision)}</span></div>
          <p>${esc(tidy(report.probable_root_cause))}</p>
          <div class="review-actions" role="group" aria-label="Review probable root cause">${reviewButtonsHtml("root", rootDecision, "probable root cause")}</div>
        </div>
        ${renderFixes()}
        <div class="grid cols-2"><div><h3 style="font-size:16px;margin:0 0 10px">How it happened</h3><ol class="chain">${(report.causal_chain || []).map((e) => `<li>${esc(tidy(e.summary))}</li>`).join("")}</ol></div>
        <div class="stack">${alternatives.length ? `<div><h3 style="font-size:16px;margin:0 0 8px">Ruled less likely</h3><ul class="plain alt-hypotheses">${alternatives.map((a, index) => {
          const key = `alt-${index}`;
          const altDecision = isReviewDecision(review[key]) ? review[key] : null;
          return `<li data-hypothesis="${key}"><div class="alt-hypothesis-row"><div class="alt-hypothesis-text"><span>${esc(tidy(a.summary))} <span class="muted">(${esc(titleCase(a.confidence?.level || "n/a"))})</span></span><span data-review-badge>${reviewBadgeHtml(altDecision)}</span></div><div class="review-actions" role="group" aria-label="Review alternative hypothesis ${index + 1}">${reviewButtonsHtml(key, altDecision, `alternative hypothesis ${index + 1}`)}</div></div></li>`;
        }).join("")}</ul></div>` : ""}
        ${report.uncertainty ? `<div class="alert warn">${ICON.warn}<div><b>What it could not check</b>${esc(tidy(report.uncertainty))}</div></div>` : ""}</div></div></div>`;
  };

  // Load previously saved review decisions for this incident.
  const storageKey = `roottrace-fixes-${id}`;
  let decisions = {};

  try {
    const saved = localStorage.getItem(storageKey);
    if (saved) {
      const parsed = JSON.parse(saved);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        decisions = Object.fromEntries(
          Object.entries(parsed).filter(([, value]) =>
            ["approved", "rejected"].includes(value)
          )
        );
      }
    }
  } catch {
    // If storage is unavailable or invalid, all fixes remain Pending.
  }

  // Generate stable keys from fix contents; distinguish identical duplicates.
  const remediations = report?.remediations || [];
  const occurrences = new Map();
  const fixes = remediations.map((fix) => {
    const signature = JSON.stringify([
      fix.kind ?? "",
      fix.layer ?? "",
      fix.action ?? "",
      fix.rationale ?? "",
    ]);
    const occurrence = occurrences.get(signature) || 0;
    occurrences.set(signature, occurrence + 1);
    return {
      fix,
      key: `${encodeURIComponent(signature)}-${occurrence}`,
    };
  });

  const renderFixes = () => {
    if (!fixes.length) return "";

    const approvedCount = fixes.filter(({ key }) => decisions[key] === "approved").length;

    const rows = fixes.map(({ fix, key }) => {
      const decision = decisions[key] || "pending";
      const badge = decision === "approved"
        ? '<span class="badge blue">Approved</span>'
        : decision === "rejected"
          ? '<span class="badge red">Rejected</span>'
          : '<span class="badge">Pending</span>';

      return `<tr>
        <td>
          <span class="badge ${fix.kind === "mitigate" ? "amber" : fix.kind === "investigate" ? "" : "blue"}">${esc(titleCase(fix.kind))}</span>
          <div class="muted" style="font-size:12px;margin-top:4px">${esc(layerName(fix.layer))}</div>
        </td>
        <td>${esc(tidy(fix.action))}</td>
        <td class="muted">${esc(tidy(fix.rationale))}</td>
        <td>
          <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">
            ${badge}
            <button type="button" class="btn" data-fix-key="${esc(key)}" data-fix-decision="approved" aria-pressed="${decision === "approved"}">Approve</button>
            <button type="button" class="btn" data-fix-key="${esc(key)}" data-fix-decision="rejected" aria-pressed="${decision === "rejected"}">Reject</button>
          </div>
        </td>
      </tr>`;
    }).join("");

    return `<div>
      <h3 style="font-size:16px;margin:0 0 8px">Suggested fixes</h3>
      <p class="muted" id="fix-review-summary" aria-live="polite" style="margin:0 0 10px">
        ${approvedCount} of ${fixes.length} fixes approved
      </p>
      <div class="table-wrap" style="border:1px solid var(--line);border-radius:8px">
        <table>
          <thead>
            <tr><th>Type</th><th>Action</th><th>Why</th><th>Review decision</th></tr>
          </thead>
          <tbody>${rows}</tbody>
        </table>
      </div>
    </div>`;
  };

  const tabs = [["cause", "Root cause and fixes"], ["graph", "Failure graph"], ["agents", "How the agents worked"], ["timeline", "Timeline"], ["evidence", `Evidence (${data.events.length})`], ["findings", `Findings (${data.findings.length})`]];

  const panels = {
    cause: renderCausePanel,
    graph: () => failureGraph(data, report),
    agents: () => walkthrough(incident, data),
    timeline: () => ((report?.timeline || p.timeline || []).length
      ? `<div class="table-wrap" style="border:1px solid var(--line);border-radius:8px"><table><thead><tr><th>Time (UTC)</th><th>What happened</th></tr></thead><tbody>${[...(report?.timeline || p.timeline)].sort((a, b) => String(a.timestamp).localeCompare(String(b.timestamp))).map((t) => `<tr><td class="mono nowrap">${when(t.timestamp, false)}</td><td>${esc(tidy(t.summary))}</td></tr>`).join("")}</tbody></table></div>`
      : '<div class="empty"><b>No timeline saved</b></div>'),
    evidence: () => (data.events.length ? `<p class="muted" style="margin-top:0">The exact log lines and metrics behind this incident. Click a row to see the raw record.</p><div class="table-wrap" style="border:1px solid var(--line);border-radius:8px"><table><thead><tr><th>Time (UTC)</th><th>Layer</th><th>Severity</th><th>Message</th></tr></thead><tbody>${data.events.map((e) => `<tr><td class="mono nowrap">${when(e.payload.timestamp, false)}</td><td class="nowrap">${esc(layerName(e.payload.layer))}</td><td class="nowrap">${esc(titleCase(e.payload.severity))}</td><td><details class="row-details"><summary>${esc(e.payload.message || e.payload.event_id)}</summary><pre class="json">${esc(JSON.stringify(e.payload, null, 2))}</pre></details></td></tr>`).join("")}</tbody></table></div>` : '<div class="empty"><b>No evidence saved</b></div>'),
    findings: () => (data.findings.length ? `<div class="stack">${data.findings.map((f) => { const d = f.payload.finding || {}; return `<div class="container" style="margin:0"><div class="container-head"><div><h2 style="font-size:16px">${esc(f.payload.specialist)} · ${esc(layerName(f.payload.layer))}: ${esc(titleCase(d.error_type || "finding"))}</h2><p>Confidence ${esc(confidence(d.confidence))}</p></div>${status(f.payload.severity === "critical" || f.payload.severity === "error" ? "bad" : "warn", titleCase(f.payload.severity || ""))}</div><div class="container-body"><ul class="plain">${(d.observations || []).map((o) => `<li>${esc(tidy(o.statement))}</li>`).join("")}</ul>${(d.symptoms || []).length ? `<p class="muted" style="margin:8px 0 0">Symptoms: ${esc(d.symptoms.map((x) => tidy(x?.statement ?? x)).join(", "))}</p>` : ""}</div></div>`; }).join("")}</div>` : '<div class="empty"><b>No specialist findings saved</b></div>'),
  };
  app.innerHTML = pageHead([["RootTrace", "#/"], ["Incidents", "#/incidents"], [title]], title, esc(summaryOf(p)), `${download}${example ? "" : replay}`) +
    (example ? `<div class="alert info" style="margin-bottom:20px">${ICON.info}<div><b>Saved example, not a live analysis</b>A real RootTrace result for the made-up sample incident, saved on ${esc(when(example.analyzed_at))} UTC. No AI is running now.</div></div>` : "") +
    container("Details", `<div class="kv">${kv}</div>`) +
    container("Severity & Business Impact", `<div class="kv">${impactKv}</div>`, { description: esc(impact.sentence) }) +
    investigationEvaluation(incident, data, report) +
    incidentMap(p, report) +
    `<section class="container"><div class="tabs" role="tablist">${tabs.map(([key, label], i) => `<button role="tab" data-tab="${key}" aria-selected="${i === 0}">${esc(label)}</button>`).join("")}</div><div class="tab-panel" id="panel">${panels.cause()}</div></section>`;
  const panel = document.getElementById("panel");
  panel.addEventListener("click", (event) => {
    const button = event.target.closest("button[data-review-key]");
    if (!button || !report || button.disabled) return;
    const { reviewKey, reviewDecision, reviewAction } = button.dataset;
    if (!(reviewKey === "root" || /^alt-\d+$/.test(reviewKey))) return;
    let nextDecision = null;
    if (reviewAction === "clear") {
      delete review[reviewKey];
    } else if (isReviewDecision(reviewDecision)) {
      review[reviewKey] = reviewDecision;
      nextDecision = reviewDecision;
    } else {
      return;
    }
    saveReview(reviewId, review);
    const item = panel.querySelector(`[data-hypothesis="${reviewKey}"]`);
    if (item) {
      const badgeSlot = item.querySelector("[data-review-badge]");
      if (badgeSlot) badgeSlot.innerHTML = reviewBadgeHtml(nextDecision);
      item.querySelectorAll("button[data-review-decision]").forEach((btn) => {
        btn.setAttribute("aria-pressed", String(btn.dataset.reviewDecision === nextDecision));
      });
      const clearBtn = item.querySelector('button[data-review-action="clear"]');
      if (clearBtn) {
        const wasFocused = typeof document !== "undefined" && document.activeElement === clearBtn;
        clearBtn.disabled = !nextDecision;
        if (!nextDecision && wasFocused) {
          item.querySelector('button[data-review-decision="accepted"]')?.focus();
        }
      }
    }
    const summaryEl = document.getElementById("review-summary");
    if (summaryEl) summaryEl.textContent = reviewSummaryText(review, alternatives.length);
  });
  panel.addEventListener("click", (event) => {
    const button = event.target.closest("[data-fix-decision]");
    if (!button || !panel.contains(button)) return;
    const key = button.dataset.fixKey;
    const decision = button.dataset.fixDecision;
    if (!key || !["approved", "rejected"].includes(decision)) return;
    decisions[key] = decision;
    try {
      localStorage.setItem(storageKey, JSON.stringify(decisions));
    } catch {
      // Keep the current decision visible even if storage is unavailable.
    }
    panel.innerHTML = panels.cause();
  });
  app.querySelectorAll("[data-tab]").forEach((button) => button.addEventListener("click", () => {
    app.querySelectorAll("[data-tab]").forEach((b) => b.setAttribute("aria-selected", String(b === button)));
    panel.innerHTML = panels[button.dataset.tab]();
  }));

  app.querySelectorAll("[data-download]").forEach((button) => button.addEventListener("click", () => {
    const json = button.dataset.download === "json";
    const blob = new Blob([json ? JSON.stringify(report, null, 2) : report.markdown], { type: json ? "application/json" : "text/markdown" });
    const link = Object.assign(document.createElement("a"), { href: URL.createObjectURL(blob), download: `rca-report.${json ? "json" : "md"}` });
    link.click();
    URL.revokeObjectURL(link.href);
  }));
  document.getElementById("replay")?.addEventListener("click", async () => {
    try {
      const datasetId = p.dataset_id;
      const job = await api(`/datasets/${encodeURIComponent(datasetId)}/analysis`, { method: "POST" });
      state.analysis = { dataset: { dataset_id: datasetId, filename: "Replay of " + title, validation: {} }, job, started: Date.now() };
      location.hash = "#/analyze";
      poll();
    } catch (error) { app.insertAdjacentHTML("beforeend", failure(error)); }
  });
}


// ---------- analyze ----------
function renderAnalyze() {
  const a = state.analysis;
  const frozen = isAnalysisFrozen();
  const freezeNotice = frozen ? '<div class="alert bad critical-freeze"><div><b>Frozen until the critical incident is acknowledged</b></div></div>' : "";
  const head = pageHead([["RootTrace", "#/"], ["Run analysis"]], "Run analysis", "Upload logs and metrics, then let the agents find the root cause. A run usually takes 3 to 10 minutes.");
  if (!a) {
    app.innerHTML = head + freezeNotice + `<div class="grid cols-2">
      ${container("Upload your logs", `<label class="drop" id="drop"><input id="file" type="file" accept=".json,.jsonl" hidden ${frozen ? "disabled" : ""}>
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 15V4M7.5 8.5 12 4l4.5 4.5M4 15v3a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-3"/></svg>
        <b>Drop a JSON or JSONL file here, or click to choose one</b><span class="muted">For example the incident.jsonl the Splitwise collector writes.</span></label>`)}
      ${container("Try the sample incident", `<p style="margin-top:0">A small made-up incident: a Redis database slowed down because its VM ran out of CPU. Good for a quick demo.</p><div class="actions"><button class="btn primary" id="sample" ${frozen ? "disabled" : ""}>Use the sample</button> ${EXAMPLE_LINK}</div><p class="muted" style="margin-bottom:0">No API keys? Open the example to see a saved result.</p>`)}</div>`;
    const drop = document.getElementById("drop");
    const file = document.getElementById("file");
    file.addEventListener("change", () => file.files[0] && upload(file.files[0]));
    drop.addEventListener("dragover", (e) => { e.preventDefault(); drop.classList.add("over"); });
    drop.addEventListener("dragleave", () => drop.classList.remove("over"));
    drop.addEventListener("drop", (e) => { e.preventDefault(); drop.classList.remove("over"); if (e.dataTransfer.files[0]) upload(e.dataTransfer.files[0]); });
    document.getElementById("sample").addEventListener("click", async () => {
      const text = await (await fetch("sample.jsonl")).text();
      upload(new File([text], "redis_vm_cpu_incident.jsonl", { type: "application/json" }));
    });
    return;
  }
  const stages = ["Uploaded", "Queued", "Analyzing", "Report ready"];
  const job = a.job;
  const at = !job ? 0 : job.status === "queued" ? 1 : job.status === "running" ? 2 : 3;
  const failed = job && ["failed", "cancelled"].includes(job.status);
  const progress = `<ol class="progress">${stages.map((s, i) => `<li class="${failed && i === at ? "fail" : i < at || (i === at && at === 3 && !failed) ? "done" : i === at ? "now" : ""}">${s}</li>`).join("")}</ol>`;
  const v = a.dataset.validation || {};
  let result = "";
  if (!job) {
    result = `<button class="btn primary" id="start" ${frozen ? "disabled" : ""}>Start analysis</button>`;
  } else if (["queued", "running"].includes(job.status)) {
    const seconds = Math.round((Date.now() - a.started) / 1000);
    result = `<span class="status info"><span class="spinner"></span>The agents are working… ${Math.floor(seconds / 60)}m ${seconds % 60}s</span>`;
  } else if (failed) {
    result = `<div class="alert bad">${ICON.bad}<div><b>The analysis ${esc(job.status)}.</b>${esc(job.error || "")}</div></div><p><button class="btn" id="retry" ${frozen ? "disabled" : ""}>Retry</button> <button class="btn-link" id="reset">Analyze another file</button></p>`;
  } else {
    const link = a.incident ? `<a class="btn primary" href="#/incidents/${esc(a.incident)}">View root cause</a>` : '<a class="btn primary" href="#/incidents">View incidents</a>';
    result = `<div class="alert ok">${ICON.ok}<div><b>Analysis ${esc(job.status)}.</b>The results are ready.</div></div><p>${link} <button class="btn-link" id="reset">Analyze another file</button></p>`;
  }
  app.innerHTML = head + freezeNotice + container("Analysis", `${progress}<div class="kv" style="margin:18px 0">${[["File", esc(a.dataset.filename)], ["Records", esc(v.record_count ?? "—")], ["Format", esc(String(v.format || "—").toUpperCase())], ["Job", `<span class="mono">${esc(job ? job.job_id.slice(0, 8) : "not started")}</span>`]].map(([k, val]) => `<div><div class="k">${k}</div><div class="v">${val}</div></div>`).join("")}</div>${result}`);
  document.getElementById("start")?.addEventListener("click", start);
  document.getElementById("retry")?.addEventListener("click", retry);
  document.getElementById("reset")?.addEventListener("click", () => { state.analysis = null; renderAnalyze(); });
}
async function upload(file) {
  if (isAnalysisFrozen()) return;
  const body = new FormData();
  body.append("file", file, file.name);
  try {
    state.analysis = { dataset: await api("/datasets", { method: "POST", body }), job: null };
    renderAnalyze();
  } catch (error) {
    app.insertAdjacentHTML("beforeend", failure(error));
  }
}
async function start() {
  if (isAnalysisFrozen()) return;
  try {
    state.analysis.job = await api(`/datasets/${state.analysis.dataset.dataset_id}/analysis`, { method: "POST" });
    state.analysis.started = Date.now();
    poll();
  } catch (error) { app.insertAdjacentHTML("beforeend", failure(error)); }
}
async function retry() {
  if (isAnalysisFrozen()) return;
  state.analysis.job = await api(`/analysis-jobs/${state.analysis.job.job_id}/retry`, { method: "POST" });
  state.analysis.started = Date.now();
  poll();
}
function poll() {
  clearInterval(state.poller);
  const tick = async () => {
    const a = state.analysis;
    if (!a || !a.job) return clearInterval(state.poller);
    a.job = await api(`/analysis-jobs/${a.job.job_id}`);
    if (!["queued", "running"].includes(a.job.status)) {
      clearInterval(state.poller);
      const artifacts = await api(`/analysis-jobs/${a.job.job_id}/artifacts`);
      const incidents = artifacts.filter((x) => x.kind === "incident");
      a.incident = (incidents.find((x) => x.payload.analysis_outcome === "rca_reported") || incidents[0] || {}).artifact_id;
      state.incidents = null;
      allIncidents().catch(() => {});
    }
    if (location.hash.startsWith("#/analyze")) renderAnalyze();
  };
  renderAnalyze();
  state.poller = setInterval(tick, 3000);
}

function renderHow() {
  const steps = [["Collect", "Copy the app log over SSH and read EC2 metrics from CloudWatch with a read-only role."],
    ["Clean and group", "Normalize formats, route events to layers, and group events close in time into incidents."],
    ["Specialist agents", "A database agent and a VM agent each read only their layer's evidence."],
    ["Correlate", "Link events across layers by time order, topology and shared components."],
    ["Report and verify", "The main agent names the root cause and fixes; code rejects any claim without a real log line."]];
  app.innerHTML = pageHead([["RootTrace", "#/"], ["How it works"]], "How it works", "From raw logs to a verified root cause in five steps.") +
    container("Pipeline", `<div class="how-steps">${steps.map(([t, d], i) => `<div><span class="badge">Step ${i + 1}</span><b style="margin-top:6px">${t}</b><span>${d}</span></div>`).join("")}</div>`) +
    container("What is AI and what is code", `<div class="grid cols-2"><div><h3 style="font-size:15px;margin:0 0 6px">Plain code</h3><ul class="plain"><li>Collecting logs and metrics</li><li>Normalizing and removing duplicates</li><li>Routing events to layers and grouping incidents</li><li>Anomaly rules and correlation scoring</li><li>Checking every AI answer against the evidence</li></ul></div><div><h3 style="font-size:15px;margin:0 0 6px">AI agents</h3><ul class="plain"><li>Database agent (A1) and VM agent (A2)</li><li>Hypervisor agent (A3) when host data exists</li><li>Main RCA agent: root cause, cause-and-effect chain, fixes</li></ul></div></div>`);
}

// ---------- router ----------
async function route() {
  clearInterval(state.poller);
  const hash = location.hash || "#/";
  const [, section, id] = hash.split("/");
  document.querySelectorAll("[data-nav]").forEach((link) => link.classList.toggle("active", link.dataset.nav === (section || "dashboard")));
  if (section === "analyze" || section === "how" || (section === "incidents" && id)) allIncidents().catch(() => {});
  try {
    if (section === "incidents" && id) await renderIncident(decodeURIComponent(id));
    else if (section === "incidents") await renderIncidents();
    else if (section === "analyze") { renderAnalyze(); if (state.analysis?.job && ["queued", "running"].includes(state.analysis.job.status)) poll(); }
    else if (section === "how") renderHow();
    else await renderDashboard();
  } catch (error) {
    app.innerHTML = failure(error);
  }
  updateCriticalAlert();
  app.focus({ preventScroll: true });
}
app.addEventListener("click", (event) => {
  const row = event.target.closest("tr[data-href]");
  if (row && !event.target.closest("a, button, summary")) location.hash = row.dataset.href;
});
document.getElementById("critical-alert").addEventListener("click", (event) => {
  const acknowledge = event.target.closest("[data-acknowledge]");
  if (acknowledge) acknowledgeCriticalIncident(acknowledge.dataset.acknowledge);
});
document.addEventListener("click", () => {
  if (!state.criticalIncident || state.buzzerPlayed) return;
  state.buzzerPlayed = true;
  playCriticalBeep();
}, true);
document.addEventListener("click", (event) => {
  if (isAnalysisFrozen() && event.target.closest('a[href="#/analyze"]')) event.preventDefault();
});
async function checkBackend() {
  const badge = document.getElementById("backend-status");
  try {
    const response = await fetch("/healthz");
    badge.className = `topbar-status ${response.ok ? "up" : "down"}`;
    badge.lastChild.textContent = response.ok ? "API connected" : "API error";
  } catch {
    badge.className = "topbar-status down";
    badge.lastChild.textContent = "API unreachable";
  }
}
// ---------- theme ----------
const SUN = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>';
const MOON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z"/></svg>';
const prefersDark = window.matchMedia("(prefers-color-scheme: dark)");
const currentTheme = () => document.documentElement.dataset.theme || (prefersDark.matches ? "dark" : "light");
function drawToggle() {
  const dark = currentTheme() === "dark";
  const button = document.getElementById("theme-toggle");
  button.innerHTML = `${dark ? SUN : MOON}${dark ? "Light" : "Dark"}`;
  button.setAttribute("aria-label", `Switch to ${dark ? "light" : "dark"} theme`);
}
document.getElementById("theme-toggle").addEventListener("click", () => {
  const next = currentTheme() === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = next;
  try { localStorage.setItem("cloudrca-theme", next); } catch { /* the choice just is not remembered */ }
  drawToggle();
});
prefersDark.addEventListener("change", drawToggle);
drawToggle();

window.addEventListener("hashchange", route);
checkBackend();
route();
