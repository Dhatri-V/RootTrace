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
  const parent = crumbs.length > 2 ? crumbs[crumbs.length - 2] : null;
  return `<div class="page-head"><div>${parent ? `<a class="back" href="${parent[1]}">← ${esc(parent[0])}</a>` : ""}<h1>${esc(title)}</h1>${description ? `<p>${description}</p>` : ""}</div><div class="actions">${actions}</div></div>`;
}
const loading = () => `<div class="container"><div class="empty"><span class="status info"><span class="spinner"></span>Loading…</span></div></div>`;
const failure = (error) => `<div class="alert bad">${ICON.bad}<div><b>Could not load data from the RootTrace API.</b>${esc(error.message || error)}</div></div>`;

// ---------- failure map (the saved correlation graph with the report's causal chain on top) ----------
const GRAPH_MAX_EDGES = 30;
function graphView(graph, report, events) {
  const byId = new Map(events.map((e) => [String(e.payload.event_id), e.payload]));
  const source = graph?.nodes?.length ? graph.nodes : [...byId.values()].map((e) => ({ node_id: `event:${e.event_id}`, event_id: e.event_id, layer: e.layer, timestamp: e.timestamp }));
  const known = new Map(source.map((n) => [n.node_id, n]));
  const order = (a, b) => String(a.timestamp).localeCompare(String(b.timestamp)) || String(a.event_id).localeCompare(String(b.event_id));
  const nodeOf = new Map([...known.values()].map((n) => [String(n.event_id), n]));
  // Each causal step cites its events; joining them in time order draws the path the report describes.
  const causal = new Map();
  for (const step of report?.causal_chain || []) {
    const cited = [...new Set((step.evidence || []).map((ref) => nodeOf.get(String(ref.reference_id))).filter(Boolean))].sort(order);
    cited.slice(1).forEach((node, i) => causal.set(`${cited[i].node_id}|${node.node_id}`, tidy(step.summary)));
  }
  const links = (graph?.edges || []).filter((e) => known.has(e.source_id) && known.has(e.target_id)).sort((a, b) => b.score - a.score);
  const shownLinks = links.slice(0, GRAPH_MAX_EDGES);
  const used = new Set([...causal.keys()].flatMap((key) => key.split("|")).concat(shownLinks.flatMap((e) => [e.source_id, e.target_id])));
  const nodes = (used.size ? [...known.values()].filter((n) => used.has(n.node_id)) : [...known.values()].slice(0, GRAPH_MAX_EDGES)).sort(order);
  return { nodes, links: shownLinks, totalNodes: known.size, causal, byId };
}
const PLAY = '<svg viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><path d="M4 2.5v11l9-5.5z"/></svg>';
const PAUSE = '<svg viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><path d="M4 2.5h3v11H4zM9 2.5h3v11H9z"/></svg>';
const failureMap = () => `<section class="map" aria-label="Failure map">
    <div class="map-canvas" role="region" aria-label="Events by layer, in time order" tabindex="0"></div>
    <div class="map-controls"><button type="button" class="btn play">${PLAY}<span>Play the failure</span></button><input type="range" min="1" step="1" aria-label="Move through the failure"><output></output></div>
    <div class="map-readout" aria-live="polite"></div><p class="map-note"></p></section>`;
let stopPlayback = () => {};
function mountFailureMap(root, { payload, report, data, onSelect = () => {} }) {
  stopPlayback();
  const { nodes, links, totalNodes, causal, byId } = graphView(data.graph?.payload, report, data.events);
  const canvas = root.querySelector(".map-canvas"), button = root.querySelector(".play"), range = root.querySelector("input"), clock = root.querySelector("output"), readout = root.querySelector(".map-readout");
  if (!nodes.length) {
    canvas.innerHTML = '<div class="empty"><b>Nothing to map</b>This incident has no saved events.</div>';
    root.querySelector(".map-controls").hidden = true;
    return () => {};
  }
  const hot = new Set([...causal.keys()].flatMap((key) => key.split("|")));
  const affected = new Set([...(payload.affected_layers || []), ...nodes.map((n) => n.layer)]);
  const withData = LAYERS.filter(([id]) => affected.has(id));
  const shownLayers = withData.length ? withData : LAYERS;
  const quiet = LAYERS.filter((layer) => !shownLayers.includes(layer)).map(([, name]) => name);
  root.querySelector(".map-note").textContent = quiet.length ? `No logs from: ${quiet.join(", ")}.` : "";
  const seconds = (node) => new Date(node.timestamp).toISOString().slice(11, 19);
  const message = (node) => tidy(byId.get(String(node.event_id))?.message || node.event_id);
  const index = new Map(nodes.map((n, i) => [n.node_id, i]));
  let cursor = nodes.length, selected = Math.max(0, nodes.findIndex((n) => hot.has(n.node_id))), timer = null, width = 0;
  range.max = nodes.length;

  const draw = (animate = false) => {
    const phone = canvas.clientWidth < 560, left = phone ? 108 : 148, right = 40;
    // Whole pixels, rounded down: a fraction too wide would show a scrollbar.
    width = Math.max(Math.floor(canvas.getBoundingClientRect().width), left + right + nodes.length * 30);
    let y = 0;
    const lanes = shownLayers.map(([id, name]) => {
      const lane = { id, name, kind: id === report?.root_cause_layer ? "root" : "hit", y, h: 92 };
      y += lane.h;
      return lane;
    });
    const height = y + 32, laneOf = Object.fromEntries(lanes.map((l) => [l.id, l]));
    const step = (width - left - right) / Math.max(1, nodes.length - 1);
    const at = nodes.map((n, i) => ({ x: left + 16 + i * ((width - left - right - 16) / Math.max(1, nodes.length - 1)), y: (laneOf[n.layer] || lanes[0]).y + (laneOf[n.layer] || lanes[0]).h / 2 }));
    const curve = (i, j) => {
      const a = at[i], b = at[j], mid = (a.x + b.x) / 2;
      return a.y === b.y ? `M${a.x} ${a.y}Q${mid} ${a.y - (Math.abs(j - i) > 1 ? 34 : 0)} ${b.x} ${b.y}` : `M${a.x} ${a.y}C${mid} ${a.y} ${mid} ${b.y} ${b.x} ${b.y}`;
    };
    const laneArt = lanes.map((l) => `<g class="lane ${l.kind}"><rect x="0" y="${l.y}" width="${width}" height="${l.h}"/>
        <text class="lane-name" x="16" y="${l.y + 43}">${l.name}</text><text class="lane-state" x="16" y="${l.y + 63}">${l.kind === "root" ? "Started here" : "Affected"}</text></g>`).join("");
    const pick = nodes[selected].node_id;
    const weak = links.filter((e) => !causal.has(`${e.source_id}|${e.target_id}`) && (e.source_id === pick || e.target_id === pick))
      .map((e) => [index.get(e.source_id), index.get(e.target_id)]).filter(([i, j]) => Math.max(i, j) < cursor).map(([i, j]) => `<path class="weak" d="${curve(i, j)}"/>`).join("");
    const strong = [...causal].map(([key, summary]) => {
      const [i, j] = key.split("|").map((id) => index.get(id));
      if (Math.max(i, j) >= cursor) return "";
      return `<path class="cause${animate && Math.max(i, j) === cursor - 1 ? " new" : ""}" pathLength="1" d="${curve(i, j)}"><title>${esc(summary)}</title></path>`;
    }).join("");
    const every = Math.max(1, Math.ceil(64 / step));
    const dots = nodes.map((n, i) => `<g class="node${hot.has(n.node_id) ? " hot" : ""}${i === selected ? " selected" : ""}${i >= cursor ? " later" : ""}" data-node="${i}" role="button" tabindex="0" aria-pressed="${i === selected}" aria-label="${esc(`${seconds(n)}, ${layerName(n.layer)}: ${message(n)}`)}">
        <circle class="hit-area" cx="${at[i].x}" cy="${at[i].y}" r="18"/><circle class="ring" cx="${at[i].x}" cy="${at[i].y}" r="12"/><circle class="dot" cx="${at[i].x}" cy="${at[i].y}" r="${hot.has(n.node_id) ? 7 : 5}"/>
        ${i % every === 0 ? `<text x="${at[i].x}" y="${height - 11}" text-anchor="middle">${seconds(n)}</text>` : ""}</g>`).join("");
    const head = cursor < nodes.length ? `<line class="playhead" x1="${at[cursor - 1].x}" x2="${at[cursor - 1].x}" y1="0" y2="${height - 24}"/>` : "";
    canvas.innerHTML = `<svg width="${width}" height="${height}" viewBox="0 0 ${width} ${height}">${laneArt}${head}${weak}${strong}${dots}</svg>`;
    const node = nodes[selected], event = byId.get(String(node.event_id)) || {};
    range.value = cursor;
    range.setAttribute("aria-valuetext", seconds(nodes[cursor - 1]));
    clock.textContent = `${cursor} of ${nodes.length}${nodes.length < totalNodes ? ` (${totalNodes} saved)` : ""}`;
    readout.innerHTML = `<time>${seconds(node)}</time><b>${esc(layerName(node.layer))}</b><code>${esc(message(node))}</code>${event.severity === "error" || event.severity === "critical" ? `<span class="badge red">${esc(titleCase(event.severity))}</span>` : ""}`;
  };
  const stop = () => { clearInterval(timer); timer = null; button.innerHTML = `${PLAY}<span>Play the failure</span>`; };
  const select = (i, notify = true) => { selected = i; draw(); if (notify) onSelect(String(nodes[i].event_id)); };
  stopPlayback = () => { clearInterval(timer); timer = null; };
  button.addEventListener("click", () => {
    if (timer) return stop();
    if (cursor >= nodes.length) cursor = 0;
    const tick = () => {
      if (!root.isConnected) return stopPlayback();
      cursor += 1;
      selected = cursor - 1;
      draw(true);
      onSelect(String(nodes[selected].event_id));
      if (cursor >= nodes.length) stop();
    };
    button.innerHTML = `${PAUSE}<span>Pause</span>`;
    timer = setInterval(tick, 900);
    tick();
  });
  range.addEventListener("input", () => { stop(); cursor = Number(range.value); select(cursor - 1); });
  const choose = (event) => {
    const target = event.target.closest("[data-node]");
    if (!target || (event.type === "keydown" && event.key !== "Enter" && event.key !== " ")) return;
    event.preventDefault();
    stop();
    const i = Number(target.dataset.node);
    if (i >= cursor) cursor = i + 1;
    select(i);
    canvas.querySelector(`[data-node="${i}"]`).focus({ preventScroll: true });
  };
  canvas.addEventListener("click", choose);
  canvas.addEventListener("keydown", choose);
  draw();
  let seen = canvas.clientWidth;
  new ResizeObserver(() => { if (root.isConnected && canvas.clientWidth !== seen) { seen = canvas.clientWidth; draw(); } }).observe(canvas);
  return (eventId) => { const i = nodes.findIndex((n) => String(n.event_id) === eventId); if (i >= 0) { stop(); if (i >= cursor) cursor = i + 1; select(i, false); } };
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
  const durationText = durationMinutes === 0 ? "in under a minute" : durationMinutes !== null ? `over ${plural(durationMinutes, "minute")}` : "over an unknown duration";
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
      <td><a class="row-title" href="#/incidents/${esc(item.artifact_id)}" title="${esc(summaryOf(item.payload))}">${esc(item.payload.analysis_outcome === "rca_failed" ? "The analysis did not finish" : summaryOf(item.payload))}</a></td>
      <td>${outcomeStatus(item.payload.analysis_outcome)}</td>
      <td class="nowrap">${esc(layerName(item.payload.layer))}</td>
      <td class="nowrap mono">${when(item.payload.timestamp)}</td></tr>`).join("");
  return `<div class="table-wrap incident-rows"><table><thead><tr><th>Incident</th><th>Analysis</th><th>Layer</th><th>Started (UTC)</th></tr></thead><tbody>${rows}</tbody></table></div>`;
}

async function renderDashboard() {
  const head = pageHead([["Dashboard"]], "Dashboard", "", `${EXAMPLE_LINK}<a class="btn" href="#/analyze">Run analysis</a>`);
  app.innerHTML = head + loading();
  const items = await allIncidents(true);
  const found = items.filter((i) => i.payload.analysis_outcome === "rca_reported");
  const failed = items.filter((i) => i.payload.analysis_outcome === "rca_failed");
  // With nothing analyzed yet, the saved example fills the spotlight and says so.
  const example = found.length ? null : await loadExample();
  const latest = example ? example.incident : found[0];
  const data = scoped(latest, example ? example.artifacts : await jobArtifacts(latest.job_id));
  const report = data.report?.payload;
  const spotlight = report ? `<section class="spotlight"><div class="spotlight-head"><div><div class="k">${example ? "Saved example, not a live analysis" : `Latest root cause · ${esc(when(latest.payload.timestamp))} UTC`}</div>
      <p>${esc(tidy(report.probable_root_cause))}</p></div><a class="btn primary" href="#/incidents/${example ? "example" : esc(latest.artifact_id)}">Investigate</a></div>${failureMap()}</section>` : "";
  const starts = [...LAYERS.map(([id, name]) => [id, name]), ["cross_layer", "Cross-layer"]].map(([id, name]) => [name, found.filter((i) => i.payload.layer === id).length]).sort((a, b) => b[1] - a[1]);
  const number = (value, label) => `<div><dt>${label}</dt><dd>${value}</dd></div>`;
  app.innerHTML = head + `<div class="overview">${spotlight}
    <dl class="numbers">${number(items.length, "Incidents")}${number(found.length, "Root causes found")}${number(failed.length, "Failed analyses")}${found.length ? number(`${esc(starts[0][0])} <small>${starts[0][1]} of ${found.length}</small>`, "Most common starting layer") : ""}</dl></div>` +
    container("Recent incidents", incidentTable(items, { limit: 6 }), { flush: true, actions: items.length ? '<a href="#/incidents">View all</a>' : "" });
  if (report) mountFailureMap(app.querySelector(".map"), { payload: latest.payload, report, data });
}

async function renderIncidents() {
  const head = pageHead([["RootTrace", "#/"], ["Incidents"]], "Incidents", `<span id="count">${plural((state.incidents || []).length, "incident")}</span>`);
  app.innerHTML = head + loading();
  const items = await allIncidents(true);
  const options = (values, label) => `<option value="">${label}</option>` + values.map(([v, t]) => `<option value="${v}">${esc(t)}</option>`).join("");
  app.innerHTML = head + `<section class="container">
    <div class="filters"><input id="q" type="search" placeholder="Find incidents" aria-label="Find incidents">
    <select id="outcome" aria-label="Analysis outcome">${options(Object.entries(OUTCOME).map(([k, [, t]]) => [k, t]), "Any analysis outcome")}</select>
    <select id="layer" aria-label="Layer">${options([...LAYERS.map(([id, name]) => [id, name]), ["cross_layer", "Cross-layer"]], "Any layer")}</select></div>
    <div id="rows"></div></section>`;
  const draw = () => {
    const q = document.getElementById("q").value.toLowerCase();
    const outcome = document.getElementById("outcome").value;
    const layer = document.getElementById("layer").value;
    const shown = items.filter((i) => (!q || summaryOf(i.payload).toLowerCase().includes(q)) && (!outcome || i.payload.analysis_outcome === outcome) && (!layer || i.payload.layer === layer));
    document.getElementById("count").textContent = shown.length === items.length ? plural(items.length, "incident") : `${shown.length} of ${plural(items.length, "incident")}`;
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

function approvedFixes(incidentId) {
  try {
    const saved = JSON.parse(localStorage.getItem(`roottrace-fixes-${incidentId}`) || "{}");
    // Each key holds the fix as [kind, layer, action, rationale], followed by a counter.
    return Object.keys(saved).filter((key) => saved[key] === "approved").map((key) => String(JSON.parse(decodeURIComponent(key.replace(/-\d+$/, "")))[2]));
  } catch {
    return [];
  }
}
function renderSimilar(matches) {
  if (!matches.length) return "";
  return `<div class="similar"><h3>Seen before</h3><p class="muted">Earlier incidents with the same errors. Use them as a hint, not as proof.</p><ul class="plain">${matches.map((m) => {
    const approved = approvedFixes(m.artifact_id);
    return `<li><a href="#/incidents/${encodeURIComponent(m.artifact_id)}">${esc(tidy(m.summary))}</a>
      <div class="muted">${when(m.timestamp)} UTC</div>
      <details class="more"><summary>${esc(plural(m.signals.length, "matching error"))}</summary><p>${esc(tidy(m.signals[0]))}</p><p class="muted">Same component: ${esc(m.components.join(", "))}</p></details>
      <div>${approved.length ? `<b>Approved fix:</b> ${esc(tidy(approved.join(" ")))}` : '<span class="muted">No fix was approved in this browser.</span>'}</div></li>`;
  }).join("")}</ul></div>`;
}
async function renderIncident(id) {
  app.innerHTML = pageHead([["RootTrace", "#/"], ["Incidents", "#/incidents"], ["Incident"]], "Incident") + loading();
  const example = id === "example" ? await loadExample() : null;
  const incident = example ? example.incident : await api(`/incidents/${encodeURIComponent(id)}`);
  const data = scoped(incident, example ? example.artifacts : await jobArtifacts(incident.job_id));
  const p = incident.payload;
  const report = data.report ? data.report.payload : null;
  const components = [...new Set((p.affected_components || []).map((c) => c.component_id))];
  const culprit = report?.root_cause_component?.component_id;
  const title = culprit ? `${layerName(report.root_cause_layer)} problem on ${culprit}` : report && components.length ? `Incident on ${components.slice(0, 3).join(", ")}` : summaryOf(p);
  const download = report ? `<details class="menu"><summary class="btn">Download</summary><div>${report.markdown ? '<button data-download="md">Report (Markdown)</button>' : ""}<button data-download="json">Data (JSON)</button></div></details>` : "";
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
  let similarHtml = "";
  const renderAnswer = () => {
    if (!report) {
      return `<div class="alert info">${ICON.info}<div><b>No root cause report for this incident.</b>${esc(tidy(p.uncertainty || "The analysis did not produce a report."))}</div></div>`;
    }
    const rootDecision = isReviewDecision(review.root) ? review.root : null;
    return `<div class="root" data-hypothesis="root">
        <div class="k">Probable root cause</div>
        <p>${esc(tidy(report.probable_root_cause))}</p>
        <div class="verdict"><span>Confidence: ${esc(confidence(report.confidence))}</span>
          <div class="review-actions" role="group" aria-label="Review probable root cause">${reviewButtonsHtml("root", rootDecision, "probable root cause")}</div>
          <span id="review-summary" aria-live="polite">${esc(reviewSummaryText(review, alternatives.length))}</span></div>
      </div>`;
  };
  const renderCausePanel = () => (!report ? "" : `<div class="stack">
        ${renderFixes()}
        ${similarHtml}
        ${(report.causal_chain || []).length ? `<div><h3>How it happened</h3><ol class="chain">${report.causal_chain.map((e) => `<li>${esc(tidy(e.summary))}</li>`).join("")}</ol></div>` : ""}
        ${report.uncertainty ? `<div><h3>What it could not check</h3><p>${esc(tidy(report.uncertainty))}</p></div>` : ""}
        ${alternatives.length ? `<details class="more big"><summary>Other possible causes (${alternatives.length})</summary><ul class="plain">${alternatives.map((a, index) => {
          const key = `alt-${index}`;
          const altDecision = isReviewDecision(review[key]) ? review[key] : null;
          return `<li data-hypothesis="${key}"><div class="alt-hypothesis-row"><span>${esc(tidy(a.summary))} <span class="muted">(${esc(titleCase(a.confidence?.level || "n/a"))})</span></span><div class="review-actions" role="group" aria-label="Review alternative hypothesis ${index + 1}">${reviewButtonsHtml(key, altDecision, `alternative hypothesis ${index + 1}`)}</div></div></li>`;
        }).join("")}</ul></details>` : ""}</div>`);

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
      return `<li><div class="fix-meta">${esc(titleCase(fix.kind))}, ${esc(layerName(fix.layer))}</div>
        <p>${esc(tidy(fix.action))}</p>
        <details class="more"><summary>Why this fix</summary><p>${esc(tidy(fix.rationale))}</p></details>
        <div class="review-actions"><button type="button" class="btn-review" data-fix-key="${esc(key)}" data-fix-decision="approved" aria-pressed="${decision === "approved"}">${decision === "approved" ? "Approved" : "Approve"}</button>
          <button type="button" class="btn-review" data-fix-key="${esc(key)}" data-fix-decision="rejected" aria-pressed="${decision === "rejected"}">${decision === "rejected" ? "Rejected" : "Reject"}</button></div></li>`;
    }).join("");

    return `<div><div class="side-head"><h3>Suggested fixes</h3><p id="fix-review-summary" aria-live="polite">${approvedCount} of ${fixes.length} approved</p></div><ul class="fixes">${rows}</ul></div>`;
  };

  const tabs = [["evidence", `Log lines (${data.events.length})`], ["agents", "Agents"], ["findings", `Findings (${data.findings.length})`], ["timeline", "Timeline"], ["details", "Details and score"]];

  const panels = {
    cause: renderCausePanel,
    details: () => `${container("Severity & Business Impact", `<div class="kv">${impactKv}</div>`, { description: esc(impact.sentence) })}${container("Details", `<div class="kv">${kv}</div>`)}${investigationEvaluation(incident, data, report)}`,
    agents: () => walkthrough(incident, data),
    timeline: () => ((report?.timeline || p.timeline || []).length
      ? `<div class="table-wrap"><table><thead><tr><th>Time (UTC)</th><th>What happened</th></tr></thead><tbody>${[...(report?.timeline || p.timeline)].sort((a, b) => String(a.timestamp).localeCompare(String(b.timestamp))).map((t) => `<tr><td class="mono nowrap">${when(t.timestamp, false)}</td><td>${esc(tidy(t.summary))}</td></tr>`).join("")}</tbody></table></div>`
      : '<div class="empty"><b>No timeline saved</b></div>'),
    evidence: () => (data.events.length ? `<div class="table-wrap log-lines"><table><thead><tr><th>Time (UTC)</th><th>Layer</th><th>Severity</th><th>Message</th></tr></thead><tbody>${data.events.map((e) => `<tr data-event="${esc(e.payload.event_id)}" class="${esc(e.payload.severity)}"><td class="mono nowrap">${esc(new Date(e.payload.timestamp).toISOString().slice(11, 19))}</td><td class="nowrap">${esc(layerName(e.payload.layer))}</td><td class="nowrap">${esc(titleCase(e.payload.severity))}</td><td><details class="row-details"><summary>${esc(e.payload.message || e.payload.event_id)}</summary><pre class="json">${esc(JSON.stringify(e.payload, null, 2))}</pre></details></td></tr>`).join("")}</tbody></table></div>` : '<div class="empty"><b>No evidence saved</b></div>'),
    findings: () => (data.findings.length ? `<div class="stack">${data.findings.map((f) => { const d = f.payload.finding || {}; return `<div class="container" style="margin:0"><div class="container-head"><div><h2>${esc(f.payload.specialist)} · ${esc(layerName(f.payload.layer))}: ${esc(titleCase(d.error_type || "finding"))}</h2><p>Confidence ${esc(confidence(d.confidence))}</p></div>${status(f.payload.severity === "critical" || f.payload.severity === "error" ? "bad" : "warn", titleCase(f.payload.severity || ""))}</div><div class="container-body"><ul class="plain">${(d.observations || []).map((o) => `<li>${esc(tidy(o.statement))}</li>`).join("")}</ul>${(d.symptoms || []).length ? `<p class="muted" style="margin:8px 0 0">Symptoms: ${esc(d.symptoms.map((x) => tidy(x?.statement ?? x)).join(", "))}</p>` : ""}</div></div>`; }).join("")}</div>` : '<div class="empty"><b>No specialist findings saved</b></div>'),
  };
  const facts = [
    outcomeStatus(p.analysis_outcome),
    `${when(win.start || p.timestamp)}${win.end ? ` to ${when(win.end, false)}` : ""} UTC`,
    esc(impact.sentence.replace(/\.$/, "")),
  ].map((fact) => `<span>${fact}</span>`).join("");
  app.innerHTML = pageHead([["RootTrace", "#/"], ["Incidents", "#/incidents"], [title]], title, `<span class="facts">${facts}</span>`, `${download}${example ? "" : replay}`) +
    (example ? `<div class="alert info">${ICON.info}<div><b>Saved example, not a live analysis</b>A real RootTrace result for the made-up sample incident, saved on ${esc(when(example.analyzed_at))} UTC. No AI is running now.</div></div>` : "") +
    `<div class="workspace"><section class="answer" aria-label="Root cause">${renderAnswer()}</section>${failureMap()}
      <section class="data"><div class="tabs" role="tablist">${tabs.map(([key, label], i) => `<button role="tab" data-tab="${key}" aria-selected="${i === 0}">${esc(label)}</button>`).join("")}</div><div class="tab-panel" id="data-panel">${panels[tabs[0][0]]()}</div></section>
      <aside class="side" id="panel" aria-label="Fixes and explanation">${panels.cause()}</aside></div>`;
  const dataPanel = document.getElementById("data-panel");
  if (!example && report) {
    api(`/incidents/${encodeURIComponent(incident.artifact_id)}/similar`).then((matches) => {
      similarHtml = renderSimilar(matches);
      const causePanel = document.getElementById("panel");
      // The user may have opened another incident while this was loading.
      if (similarHtml && dataPanel.isConnected && causePanel) causePanel.innerHTML = panels.cause();
    }).catch(() => { /* the incident is complete without this hint */ });
  }
  let current = null;
  const markLine = (eventId) => {
    current = eventId;
    dataPanel.querySelectorAll("tr[data-event]").forEach((row) => {
      row.classList.toggle("selected", row.dataset.event === eventId);
    });
  };
  const showOnMap = mountFailureMap(app.querySelector(".map"), { payload: p, report, data, onSelect: markLine });
  dataPanel.addEventListener("click", (event) => {
    const row = event.target.closest("tr[data-event]");
    if (row && !event.target.closest("pre")) { markLine(row.dataset.event); showOnMap(row.dataset.event); }
  });
  const panel = app.querySelector(".workspace");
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
    document.getElementById("panel").innerHTML = panels.cause();
    panel.querySelector(`[data-fix-key="${CSS.escape(key)}"][data-fix-decision="${decision}"]`)?.focus({ preventScroll: true });
  });
  app.querySelectorAll("[data-tab]").forEach((button) => button.addEventListener("click", () => {
    app.querySelectorAll("[data-tab]").forEach((b) => b.setAttribute("aria-selected", String(b === button)));
    dataPanel.innerHTML = panels[button.dataset.tab]();
    if (current) markLine(current);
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
    ["Specialist agents", "Database, VM and host agents each read only their own layer's evidence."],
    ["Correlate", "Link events across layers by time order, topology and shared components."],
    ["Report and verify", "The main agent names the root cause and fixes; code rejects any claim without a real log line."]];
  app.innerHTML = pageHead([["RootTrace", "#/"], ["How it works"]], "How it works", "From raw logs to a verified root cause in five steps.") +
    container("Pipeline", `<div class="how-steps">${steps.map(([t, d], i) => `<div><span class="badge">Step ${i + 1}</span><b style="margin-top:6px">${t}</b><span>${d}</span></div>`).join("")}</div>`) +
    container("What is AI and what is code", `<div class="grid cols-2"><div><h3>Plain code</h3><ul class="plain"><li>Collecting logs and metrics</li><li>Normalizing and removing duplicates</li><li>Routing events to layers and grouping incidents</li><li>Anomaly rules and correlation scoring</li><li>Checking every AI answer against the evidence</li></ul></div><div><h3>AI agents</h3><ul class="plain"><li>Database agent (A1) and VM agent (A2)</li><li>Hypervisor agent (A3) when host data exists</li><li>Main RCA agent: root cause, cause-and-effect chain, fixes</li></ul></div></div>`);
}

// ---------- router ----------
async function route() {
  clearInterval(state.poller);
  stopPlayback();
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
  scrollTo(0, 0);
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
const currentTheme = () => document.documentElement.dataset.theme || "light";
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
drawToggle();

window.addEventListener("hashchange", route);
checkBackend();
route();
