import { describe, expect, it } from "vitest";
import {
  activity,
  analysisSplit,
  countBy,
  duration,
  headline,
  hypotheses,
  incidentRows,
  latency,
  median,
  ms,
  serverLoad,
  stages,
  totals,
  within,
} from "../src/model.js";

const artifact = (id, payload = {}) => ({
  artifact_id: id,
  payload: {
    incident_id: `incident-${id}`,
    timestamp: "2026-12-29T04:00:00Z",
    analysis_outcome: "rca_reported",
    ...payload,
  },
});
const event = (at, fields = {}, source_attributes = {}) => ({
  timestamp: at,
  severity: "unknown",
  message: "",
  service: "gateway",
  metadata: { source_attributes },
  ...fields,
});

describe("incident numbers", () => {
  it("counts the same logs analyzed twice as one incident and keeps the run that found a cause", () => {
    const rows = incidentRows(
      [
        artifact("a", { incident_id: "x", analysis_outcome: "rca_failed" }),
        artifact("b", { incident_id: "x" }),
        artifact("c"),
      ],
      null,
    );
    expect(rows.map((r) => r.id).sort()).toEqual(["b", "c"]);
  });

  it("leaves unknown values empty instead of counting them as zero", () => {
    const [row] = incidentRows([artifact("a")], {
      recent: [{ artifact_id: "a", recovered: null, recovery_seconds: null }],
    });
    expect(row).toMatchObject({ confidence: null, analysisMs: null, recovered: null, recoveryMs: null });
    expect(totals([row])).toMatchObject({
      incidents: 1,
      explained: 1,
      analysisMs: null,
      confidence: null,
      tried: 0,
      recovered: 0,
    });
    expect(median([null, undefined])).toBeNull();
    expect(duration(null)).toBe("—");
  });

  it("filters by age and ranks counts", () => {
    const now = ms("2026-12-29T05:00:00Z");
    const rows = incidentRows([artifact("a"), artifact("b", { timestamp: "2026-10-30T09:58:00" })], null);
    expect(within(rows, 7, now).map((r) => r.id)).toEqual(["a"]);
    expect(within(rows, 0, now)).toHaveLength(2);
    expect(countBy([{ s: "b" }, { s: "a" }, { s: "b" }, { s: null }], (r) => r.s)).toEqual([
      { label: "b", value: 2 },
      { label: "a", value: 1 },
    ]);
  });

  it("shows the recovered incident when a newer one has the same bad commit", () => {
    const rows = [
      { id: "new", commit: "c1", recovered: null },
      { id: "fixed", commit: "c1", recovered: true },
      { id: "old", commit: null, recovered: true },
    ];
    expect(headline(rows)).toMatchObject({ id: "fixed", related: 1 });
    expect(headline([{ id: "new", commit: null, recovered: null }, rows[2]])).toMatchObject({ id: "new", related: 0 });
    expect(headline([])).toBeNull();
  });

  it("writes durations people can read", () => {
    expect([120, 8644, 38882, 60000, 481290, 7_260_000].map(duration)).toEqual([
      "120 ms",
      "8.6 s",
      "39 s",
      "1 m",
      "8 m 1 s",
      "2 h 1 m",
    ]);
  });
});

describe("one incident", () => {
  const incident = {
    analysis_outcome: "rca_reported",
    summary: "Missing column",
    root_cause_component: { component_id: "orders", layer: "application" },
    confidence: { score: 0.95 },
    alternative_hypotheses: [{ layer: "vm_guest_os", summary: "CPU", confidence: { score: 0.2 } }],
    deployment_evidence: {
      matches: [
        { service: "gateway", deployment: { version: "v1" }, errors: [] },
        {
          service: "orders",
          deployment: { version: "v23", deployed_at: "2026-12-29T04:31:37Z" },
          errors: [{ timestamp: "2026-12-29T04:31:46Z" }],
        },
      ],
    },
    duration_ms: 40000,
    main_rca_usage: { duration_ms: 14000 },
    specialist_workflow: { executions: [{ duration_ms: 20000 }, { duration_ms: 24000 }] },
  };

  it("orders the steps with real gaps and leaves out what did not happen", () => {
    const steps = stages({
      incident,
      events: [],
      job: { status: "completed", created_at: "2026-12-29T04:32:46Z", updated_at: "2026-12-29T04:33:36Z" },
      rollback: { state: "ready", detail: {} },
      fix: null,
    });
    expect(steps.map((s) => [s.key, s.gap])).toEqual([
      ["deployed", null],
      ["failed", 9000],
      ["started", 60000],
      ["found", 50000],
      ["approved", null],
      ["recovered", null],
      ["fixed", null],
    ]);
    expect(steps[0].name).toBe("v23 deployed");
  });

  it("does not show a gap of months for an old file uploaded today", () => {
    const steps = stages({
      incident: { analysis_outcome: "rca_failed" },
      events: [event("2026-10-30T10:00:00Z", { severity: "error" })],
      job: { status: "failed", created_at: "2026-12-29T04:00:00Z", updated_at: "2026-12-29T04:00:09Z" },
    });
    expect(steps.find((s) => s.key === "started").gap).toBeNull();
    expect(steps.find((s) => s.key === "found")).toMatchObject({ name: "No cause found", gap: 9000 });
  });

  it("ranks the causes and splits the analysis time", () => {
    expect(hypotheses(incident).map((h) => [h.label, h.value, h.chosen])).toEqual([
      ["orders", 0.95, true],
      ["Virtual machine", 0.2, false],
    ]);
    expect(analysisSplit(incident).map((p) => p.value)).toEqual([24000, 14000, 2000]);
    expect(analysisSplit({ duration_ms: 10, main_rca_usage: { duration_ms: 20 } })).toBeNull();
  });
});

describe("charts", () => {
  const window = { start: "2026-12-29T04:00:00Z", end: "2026-12-29T04:01:00Z" };

  it("counts customer requests once and ignores health checks", () => {
    const events = [
      event("2026-12-29T04:00:00Z", {}, { request_count: 5, error_5xx_count: 0, route: "/orders" }),
      event("2026-12-29T04:00:30Z", {}, { request_count: 4, error_5xx_count: 3, route: "/orders" }),
      event("2026-12-29T04:00:30Z", { service: "orders" }, { request_count: 4, error_5xx_count: 3 }),
      event("2026-12-29T04:00:40Z", {}, { request_count: 9, error_5xx_count: 0, route: "/readyz" }),
    ];
    const chart = activity(events, window);
    expect(chart).toMatchObject({ kind: "requests", service: "gateway" });
    expect(chart.bins.reduce((sum, b) => [sum[0] + b.ok, sum[1] + b.bad], [0, 0])).toEqual([6, 3]);
  });

  it("falls back to log records, keeps every record and copes with none", () => {
    const chart = activity([event(window.start, { severity: "error" }), event(window.end)], window);
    expect(chart.kind).toBe("records");
    expect(chart.bins.reduce((sum, b) => sum + b.ok + b.bad, 0)).toBe(2);
    expect(activity([], window).bins).toEqual([]);
  });

  it("reads latency and server load from both record styles", () => {
    expect(
      latency([
        event("2026-12-29T04:00:10Z", {}, { p95_duration_ms: 9 }),
        event("2026-12-29T04:00:00Z", {}, { p95_duration_ms: 5 }),
      ])[0].points.map((p) => p.value),
    ).toEqual([5, 9]);
    const load = serverLoad([
      event(window.start, { message: "node_cpu_usage_rate=98.4" }),
      event(window.start, {}, { metric_name: "mem_used_percent", value: 24.2 }),
      event(window.start, {}, { metric_name: "NetworkIn", value: 1 }),
    ]);
    expect(load.map((s) => [s.name, s.points[0].value])).toEqual([
      ["CPU", 98.4],
      ["Memory", 24.2],
    ]);
  });
});
