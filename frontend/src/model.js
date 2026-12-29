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
        // The logs start before the failure does, so the first error is the better time.
        at: ms(
          payload.deployment_evidence?.matches?.[0]?.errors?.[0]?.timestamp ||
            payload.timestamp ||
            payload.time_window?.start,
        ),
        service: payload.root_cause_component?.component_id || past?.service || null,
        layer: payload.root_cause_component?.layer || payload.layer || null,
        title: past?.error?.replaceAll("#", "…") || payload.summary || "Not explained",
        explained: payload.analysis_outcome === "rca_reported",
        healthy: payload.analysis_outcome === "no_anomaly_detected",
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

/** `fixes` counts every rollback ever tried; the rows only know the newest ones. */
export function totals(rows, fixes) {
  const explained = rows.filter((r) => r.explained);
  const tried = rows.filter((r) => r.recovered !== null);
  const scores = explained.map((r) => r.confidence).filter((v) => v !== null);
  return {
    incidents: rows.length,
    explained: explained.length,
    analysisMs: median(explained.map((r) => r.analysisMs)),
    confidence: scores.length ? scores.reduce((a, b) => a + b, 0) / scores.length : null,
    tried: fixes ? fixes.reduce((sum, f) => sum + f.tried, 0) : tried.length,
    recovered: fixes ? fixes.reduce((sum, f) => sum + f.recovered, 0) : tried.filter((r) => r.recovered).length,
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
/** Customer requests of one time slot. Without an error count nobody knows whether they worked, so they do not count. */
const isCounted = (a) =>
  number(a.request_count) !== null && number(a.error_5xx_count) !== null && !/readyz|healthz/.test(a.route || "");
const ORDER = ["gateway", "orders", "inventory"];

/** Requests per time slot at the service customers reach first; without request counts, log records per slot. */
export function activity(events, window, slots = 42) {
  const summaries = events.filter((e) => isCounted(attributes(e)));
  const entry = ORDER.find((name) => summaries.some((e) => e.service === name)) || summaries[0]?.service;
  const counted = summaries.filter((e) => e.service === entry);
  const usesRequests = counted.length > 1;
  const points = usesRequests
    ? counted.map((e) => ({
        at: ms(e.timestamp),
        bad: attributes(e).error_5xx_count,
        ok: attributes(e).request_count - attributes(e).error_5xx_count,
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

/** What each stretch between two steps was, and who the shop was waiting for. */
const SPANS = {
  failed: ["Deployed, not failing yet", "calm"],
  started: ["Detected by the alarm", "bad"],
  found: ["Analyzed by RootTrace", "work"],
  approved: ["Waited for approval", "wait"],
  recovered: ["Rolled back and tested", "good"],
  fixed: ["Fix opened on GitHub", "good"],
};

/** The steps as a trace: one bar per stretch, on one time axis. Null when no two steps belong together. */
export function trace(steps) {
  const known = steps.filter((step) => step.at !== null);
  // A step without a gap to the one before it (an old file uploaded today) starts the axis again.
  const first = known.findLastIndex((step) => step.gap === null);
  const shown = known.slice(first);
  if (shown.length < 2) return null;
  const start = shown[0].at;
  const end = shown.at(-1).at;
  const spans = shown.slice(1).map((step, i) => {
    const [label, tone] = SPANS[step.key];
    return { key: step.key, label, tone, from: shown[i].at, to: step.at };
  });
  const failed = shown.find((step) => step.key === "failed");
  const recovered = shown.find((step) => step.key === "recovered");
  const outage = failed && { from: failed.at, to: recovered?.at ?? end, over: Boolean(recovered) };
  return { start, end: Math.max(end, start + 1), spans, outage };
}

/** Who calls whom in the shop. Records do not say this, so only these known calls are drawn. */
const CALLS = [
  ["gateway", "orders"],
  ["orders", "inventory"],
];

/** The services in the incident's records, in call order, and the server they run on. */
export function serviceMap(incident, events) {
  const root = incident.root_cause_component;
  const parts = incident.affected_components || [];
  const names = new Set(
    [...events, ...parts.filter((p) => p.layer === "application").map((p) => ({ service: p.component_id }))]
      .map((e) => e.service)
      .filter(Boolean),
  );
  if (root && root.layer !== "vm_guest_os" && root.layer !== "host_hypervisor") names.add(root.component_id);
  const place = (name) => (ORDER.includes(name) ? ORDER.indexOf(name) : ORDER.length);
  const nodes = [...names]
    .sort((a, b) => place(a) - place(b) || a.localeCompare(b))
    .map((name) => {
      const own = events.filter((e) => e.service === name);
      const counted = own.map(attributes).filter(isCounted);
      const requests = counted.reduce((sum, a) => sum + a.request_count, 0);
      const failed = counted.reduce((sum, a) => sum + a.error_5xx_count, 0);
      const slowest = counted.map((a) => number(a.p95_duration_ms)).filter((v) => v !== null);
      return {
        name,
        requests,
        failed,
        errors: own.filter(isError).length,
        slowestMs: slowest.length ? Math.max(...slowest) : null,
        root: root?.component_id === name,
      };
    });
  const vm = parts.find((p) => p.kind === "vm")?.component_id || events.find((e) => e.vm_id)?.vm_id || null;
  const load = serverLoad(events).map((s) => ({ name: s.name, value: Math.max(...s.points.map((p) => p.value)) }));
  return {
    nodes: nodes.map((node, i) => ({
      ...node,
      calls: CALLS.some(([a, b]) => a === node.name && b === nodes[i + 1]?.name),
    })),
    host: vm && { name: vm, load, root: root?.component_id === vm },
  };
}
