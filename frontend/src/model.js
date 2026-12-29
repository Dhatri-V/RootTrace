// Turns saved incidents into the numbers the pages show. Nothing here invents a value: what was not recorded is null.

const LAYERS = {
  application: "Application",
  database: "Database",
  vm_guest_os: "Virtual machine",
  host_hypervisor: "Host",
  cross_layer: "Several layers",
};
const BAD = new Set(["error", "critical"]);
const DAY = 86_400_000;

export const layerName = (id) => LAYERS[id] || (id ? String(id).replace(/_/g, " ") : "Unknown");
export const ms = (value) => {
  if (!value) return null;
  // The API's times are UTC; a time without a zone must not be read as local.
  const text = String(value);
  const parsed = Date.parse(/(Z|[+-]\d\d:?\d\d)$/.test(text) ? text : `${text}Z`);
  return Number.isNaN(parsed) ? null : parsed;
};
const number = (value) => (typeof value === "number" && Number.isFinite(value) ? value : null);
export const isError = (event) => BAD.has(event.severity);

export function median(values) {
  const sorted = values.filter((v) => number(v) !== null).sort((a, b) => a - b);
  if (!sorted.length) return null;
  const mid = sorted.length >> 1;
  return sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
}

export function duration(value) {
  if (number(value) === null) return "—";
  if (value < 1000) return `${Math.round(value)} ms`;
  if (value < 9950) return `${(value / 1000).toFixed(1)} s`;
  const seconds = Math.round(value / 1000);
  if (seconds < 60) return `${seconds} s`;
  if (seconds < 3600) return seconds % 60 ? `${Math.floor(seconds / 60)} m ${seconds % 60} s` : `${seconds / 60} m`;
  const minutes = Math.round(seconds / 60);
  return minutes % 60 ? `${Math.floor(minutes / 60)} h ${minutes % 60} m` : `${minutes / 60} h`;
}

/** The deployment linked to the service the report blames, or the first one linked to any service. */
export function suspect(incident) {
  const matches = incident.deployment_evidence?.matches || [];
  return matches.find((m) => m.service === incident.root_cause_component?.component_id) || matches[0] || null;
}

/** One row per incident: the same logs analyzed again are still one incident. */
export function incidentRows(artifacts, history) {
  const known = new Map((history?.recent || []).map((row) => [row.artifact_id, row]));
  const byIncident = new Map();
  for (const artifact of artifacts) {
    const key = artifact.payload.incident_id || artifact.artifact_id;
    const current = byIncident.get(key);
    const better =
      !current ||
      known.has(artifact.artifact_id) ||
      (!known.has(current.artifact_id) &&
        current.payload.analysis_outcome !== "rca_reported" &&
        artifact.payload.analysis_outcome === "rca_reported");
    if (better) byIncident.set(key, artifact);
  }
  return [...byIncident.values()]
    .map(({ artifact_id: id, payload }) => {
      const past = known.get(id);
      return {
        id,
        at: ms(payload.timestamp || payload.time_window?.start),
        service: payload.root_cause_component?.component_id || past?.service || null,
        layer: payload.root_cause_component?.layer || payload.layer || null,
        title: past?.error?.replaceAll("#", "…") || payload.summary || "Not explained",
        explained: payload.analysis_outcome === "rca_reported",
        confidence: number(payload.confidence?.score),
        analysisMs: number(payload.duration_ms),
        signals: number(payload.anomaly_signals?.count),
        records: (payload.event_ids || []).length,
        commit: suspect(payload)?.deployment.commit || past?.commit_id || null,
        recovered: past?.recovered ?? null,
        recoveryMs: number(past?.recovery_seconds) === null ? null : past.recovery_seconds * 1000,
      };
    })
    .sort((a, b) => (b.at ?? 0) - (a.at ?? 0));
}

export const within = (rows, days, now) =>
  days ? rows.filter((r) => r.at !== null && now - r.at <= days * DAY) : rows;

export function totals(rows) {
  const explained = rows.filter((r) => r.explained);
  const tried = rows.filter((r) => r.recovered !== null);
  const scores = explained.map((r) => r.confidence).filter((v) => v !== null);
  return {
    incidents: rows.length,
    explained: explained.length,
    analysisMs: median(explained.map((r) => r.analysisMs)),
    confidence: scores.length ? scores.reduce((a, b) => a + b, 0) / scores.length : null,
    tried: tried.length,
    recovered: tried.filter((r) => r.recovered).length,
    records: rows.reduce((sum, r) => sum + r.records, 0),
  };
}

export function countBy(rows, key) {
  const counts = new Map();
  for (const row of rows) {
    const name = key(row);
    if (name) counts.set(name, (counts.get(name) || 0) + 1);
  }
  return [...counts]
    .map(([label, value]) => ({ label, value }))
    .sort((a, b) => b.value - a.value || a.label.localeCompare(b.label));
}

/** The newest incident; if the same bad commit was already fixed through another incident, that one tells the whole story. */
export function headline(rows) {
  const newest = rows[0];
  if (!newest) return null;
  const same = newest.commit ? rows.filter((r) => r.commit === newest.commit) : [newest];
  const main = same.find((r) => r.recovered) || newest;
  return { ...main, related: same.length - 1 };
}

/** The steps from the bad deployment to the fix, each with its real time. Steps that did not happen have no time. */
export function stages({ incident, events, job, rollback, fix }) {
  const match = suspect(incident);
  const detail = rollback?.detail || {};
  const firstError =
    ms(match?.errors?.[0]?.timestamp) ??
    events
      .filter(isError)
      .map((e) => ms(e.timestamp))
      .sort((a, b) => a - b)[0] ??
    null;
  const reported = incident.analysis_outcome === "rca_reported";
  const steps = [
    {
      key: "deployed",
      name: match ? `${match.deployment.version} deployed` : "Deployed",
      at: ms(match?.deployment.deployed_at),
      tone: "plain",
    },
    { key: "failed", name: "First error", at: firstError, tone: "bad" },
    { key: "started", name: "Analysis started", at: ms(job?.created_at), tone: "bad" },
    {
      key: "found",
      name: reported ? "Cause found" : "No cause found",
      at: ["completed", "failed"].includes(job?.status) ? ms(job.updated_at) : null,
      tone: "bad",
    },
    { key: "approved", name: "Rollback approved", at: ms(rollback?.approved_at), tone: "bad" },
    {
      key: "recovered",
      name: rollback?.state === "recovered" ? "Recovered" : "Recovery",
      at: rollback?.state === "recovered" ? ms(detail.finished_at) : null,
      tone: "good",
    },
    { key: "fixed", name: "Fix opened", at: fix?.state === "opened" ? ms(fix.approved_at) : null, tone: "good" },
  ];
  let previous = null;
  return steps.map((step) => {
    const gap = step.at !== null && previous !== null ? step.at - previous : null;
    if (step.at !== null) previous = step.at;
    return { ...step, gap: gap !== null && gap >= 0 && gap < DAY ? gap : null };
  });
}

const attributes = (event) => event.metadata?.source_attributes || {};
const ORDER = ["gateway", "orders", "inventory"];

/** Requests per time slot at the service customers reach first; without request counts, log records per slot. */
export function activity(events, window, slots = 42) {
  const summaries = events.filter(
    (e) => number(attributes(e).request_count) !== null && !/readyz|healthz/.test(attributes(e).route || ""),
  );
  const entry = ORDER.find((name) => summaries.some((e) => e.service === name)) || summaries[0]?.service;
  const counted = summaries.filter((e) => e.service === entry);
  const usesRequests = counted.length > 1;
  const points = usesRequests
    ? counted.map((e) => ({
        at: ms(e.timestamp),
        bad: attributes(e).error_5xx_count || 0,
        ok: attributes(e).request_count - (attributes(e).error_5xx_count || 0),
      }))
    : events.map((e) => ({ at: ms(e.timestamp), bad: isError(e) ? 1 : 0, ok: isError(e) ? 0 : 1 }));
  const times = points.map((p) => p.at).filter((t) => t !== null);
  if (!times.length) return { kind: "none", bins: [], service: null };
  const start = Math.min(ms(window?.start) ?? Infinity, ...times);
  const end = Math.max(ms(window?.end) ?? -Infinity, ...times, start + 1000);
  const step = Math.max(1000, Math.ceil((end - start) / slots / 1000) * 1000);
  const bins = Array.from({ length: Math.floor((end - start) / step) + 1 }, (_, i) => ({
    at: start + i * step,
    ok: 0,
    bad: 0,
  }));
  for (const point of points) {
    if (point.at === null) continue;
    const bin = bins[Math.floor((point.at - start) / step)];
    bin.ok += point.ok;
    bin.bad += point.bad;
  }
  return { kind: usesRequests ? "requests" : "records", service: usesRequests ? entry : null, bins, step, start, end };
}

const byTime = (a, b) => a.at - b.at;

/** 95th percentile response time per service, in milliseconds. */
export function latency(events) {
  const services = new Map();
  for (const event of events) {
    const value = number(attributes(event).p95_duration_ms);
    if (value === null || /readyz|healthz/.test(attributes(event).route || "")) continue;
    if (!services.has(event.service)) services.set(event.service, []);
    services.get(event.service).push({ at: ms(event.timestamp), value });
  }
  return [...services]
    .map(([name, points]) => ({ name, points: points.sort(byTime) }))
    .sort(
      (a, b) => ((ORDER.indexOf(a.name) + 9) % 9) - ((ORDER.indexOf(b.name) + 9) % 9) || a.name.localeCompare(b.name),
    )
    .slice(0, 3);
}

const METRICS = { CPUUtilization: "CPU", mem_used_percent: "Memory", node_cpu_usage_rate: "CPU" };

/** Server load in percent, from CloudWatch metrics or from "name=value" metric records. */
export function serverLoad(events) {
  const series = new Map();
  for (const event of events) {
    const written = /^(\w+)=(-?[\d.]+)$/.exec(event.message || "");
    const name = METRICS[attributes(event).metric_name || written?.[1]];
    const value = number(attributes(event).value) ?? (written ? Number(written[2]) : null);
    if (!name || number(value) === null) continue;
    if (!series.has(name)) series.set(name, []);
    series.get(name).push({ at: ms(event.timestamp), value });
  }
  return ["CPU", "Memory"]
    .filter((name) => series.has(name))
    .map((name) => ({ name, points: series.get(name).sort(byTime) }));
}

/** What the report considered, most likely first. */
export function hypotheses(incident) {
  const rows = [];
  if (incident.root_cause_component) {
    rows.push({
      label: incident.root_cause_component.component_id,
      layer: incident.root_cause_component.layer,
      value: number(incident.confidence?.score),
      text: incident.summary,
      chosen: true,
    });
  }
  for (const other of incident.alternative_hypotheses || []) {
    rows.push({
      label: other.component?.component_id || layerName(other.layer),
      layer: other.layer,
      value: number(other.confidence?.score),
      text: other.summary,
      chosen: false,
    });
  }
  return rows
    .filter((row) => row.value !== null)
    .sort((a, b) => Number(b.chosen) - Number(a.chosen) || b.value - a.value);
}

/** Where the analysis time went. Specialists run at the same time, so only the slowest one counts. */
export function analysisSplit(incident) {
  const total = number(incident.duration_ms);
  const main = number(incident.main_rca_usage?.duration_ms);
  const specialists = (incident.specialist_workflow?.executions || [])
    .map((e) => number(e.duration_ms))
    .filter((v) => v !== null);
  if (total === null || main === null) return null;
  const slowest = specialists.length ? Math.max(...specialists) : 0;
  const parts = [
    { label: "Specialist agents", value: slowest },
    { label: "Main agent", value: main },
    { label: "Checks and saving", value: total - slowest - main },
  ];
  return parts.every((part) => part.value >= 0) ? parts.filter((part) => part.value > 0) : null;
}

export const tokens = (incident) =>
  [incident.main_rca_usage, ...(incident.specialist_workflow?.executions || [])]
    .filter(Boolean)
    .reduce((sum, u) => sum + (number(u.input_tokens) || 0) + (number(u.output_tokens) || 0), 0) || null;
