import { useState } from "react";
import { api, useLoad } from "../api.js";
import { printReport } from "../print.js";
import { Bars, clock, Columns, day, Legend, Lines, Split } from "../charts.jsx";
import {
  activity,
  analysisSplit,
  countBy,
  duration,
  hypotheses,
  incidentRows,
  isError,
  latency,
  layerName,
  ms,
  serverLoad,
  stages,
  suspect,
  tokens,
} from "../model.js";
import { IncidentTrace, ServiceMap } from "../Story.jsx";
import { Card, Empty, Failure, Loading, percent, plural, Status, Tile } from "../ui.jsx";
import { Recovery } from "./Actions.jsx";
import { outcome } from "./Overview.jsx";

const COLORS = ["var(--s1)", "var(--s2)", "var(--s3)"];
const paint = (series) => series.map((s, i) => ({ ...s, color: COLORS[i], dash: i === 2 }));
const pointRows = (series, format) =>
  series.flatMap((s) => s.points.map((p) => [clock(p.at, true), s.name, format(p.value)]));

function Evidence({ events, cited }) {
  const [view, setView] = useState("errors");
  const [text, setText] = useState("");
  const [limit, setLimit] = useState(200);
  const words = text.trim().toLowerCase();
  const rows = events.filter(
    (e) =>
      (view === "all" || (view === "errors" ? isError(e) : cited.has(e.event_id))) &&
      (!words || `${e.message} ${e.service}`.toLowerCase().includes(words)),
  );
  return (
    <Card
      title="Evidence"
      note={`${plural(Math.min(rows.length, limit), "log record")} shown of ${events.length}`}
      action={
        <div className="evidence-tools">
          <div className="segments" role="group" aria-label="Records">
            {[
              ["errors", "Errors"],
              ["cited", "Used in the report"],
              ["all", "All"],
            ].map(([key, name]) => (
              <button key={key} type="button" aria-pressed={view === key} onClick={() => setView(key)}>
                {name}
              </button>
            ))}
          </div>
          <input
            type="search"
            value={text}
            onChange={(e) => setText(e.target.value)}
            placeholder="Search records"
            aria-label="Search records"
          />
        </div>
      }
    >
      {rows.length ? (
        <div className="scroll tall">
          <table className="logs">
            <thead>
              <tr>
                <th>Time</th>
                <th>Service</th>
                <th>Level</th>
                <th>Record</th>
              </tr>
            </thead>
            <tbody>
              {rows.slice(0, limit).map((e) => (
                <tr key={e.event_id}>
                  <td>{clock(ms(e.timestamp), true)}</td>
                  <td>{e.service || e.vm_id || "—"}</td>
                  <td>
                    {isError(e) ? (
                      <Status tone="bad">{e.severity}</Status>
                    ) : e.severity === "unknown" ? (
                      "metric"
                    ) : (
                      e.severity
                    )}
                  </td>
                  <td>
                    <code>{e.message}</code>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {rows.length > limit && (
            <button type="button" className="button more" onClick={() => setLimit(limit + 200)}>
              Show more
            </button>
          )}
        </div>
      ) : (
        <Empty title="No records match" />
      )}
    </Card>
  );
}

function Commit({ match }) {
  const { deployment, lines = [], elapsed_seconds: elapsed } = match;
  const added = lines.filter((l) => l.new_line).length;
  return (
    <Card title="Suspected commit" note="Matched by fixed rules, not proof">
      <div className="facts">
        <Tile label="Version" value={deployment.version} detail={String(deployment.commit).slice(0, 7)} />
        <Tile label="Deployed before the first error" value={duration(elapsed * 1000)} detail={deployment.author} />
        <Tile
          label="Changed lines shown"
          value={
            lines.length ? (
              <>
                <span className="plus">+{added}</span> <span className="minus">−{lines.length - added}</span>
              </>
            ) : (
              "Not available"
            )
          }
          detail={plural((deployment.files_changed || []).length, "file")}
        />
      </div>
      <p className="commit-name">{deployment.summary}</p>
      {lines.length > 0 && (
        <div className="diff scroll" tabIndex={0} role="region" aria-label="Changed lines">
          {lines.map((line, i) => (
            <div key={i} className={line.new_line ? "add" : "remove"}>
              <span>
                {line.path}:{line.new_line || line.old_line}
              </span>
              <code>
                {line.new_line ? "+" : "−"} {String(line.text).replace(/^[+-]/, "")}
              </code>
            </div>
          ))}
        </div>
      )}
    </Card>
  );
}

export default function Incident({ id, overview }) {
  const page = useLoad(async () => {
    const quiet = (path) => api(path).catch(() => null);
    const incident = await api(`/incidents/${encodeURIComponent(id)}`);
    const [artifacts, job] = await Promise.all([
      api(`/analysis-jobs/${incident.job_id}/artifacts`),
      quiet(`/analysis-jobs/${incident.job_id}`),
    ]);
    const own = new Set(incident.payload.event_ids || []);
    return {
      incident: incident.payload,
      job,
      artifact: incident,
      report:
        artifacts.find((a) => a.kind === "report" && a.payload.incident_id === incident.payload.incident_id)?.payload ||
        null,
      events: artifacts
        .filter((a) => a.kind === "event" && own.has(a.payload.event_id))
        .map((a) => a.payload)
        .sort((a, b) => ms(a.timestamp) - ms(b.timestamp)),
    };
  }, id);
  // Loaded apart: asking a stopped shop about a rollback can take a while and must not hold up the page.
  const repair = useLoad(async () => {
    const rollback = await api(`/incidents/${encodeURIComponent(id)}/rollback`);
    // Asked second, so a rollback that just finished already allows the fix.
    const fix = await api(`/incidents/${encodeURIComponent(id)}/fix-pull-request`);
    return { rollback, fix };
  }, id);
  if (page.error) return <Failure error={page.error} retry={page.refresh} />;
  if (!page.data) return <Loading />;
  const { incident, report, events, job, artifact } = page.data;
  const { rollback, fix } = repair.data || {};
  const [row] = incidentRows([artifact], overview.data?.history);
  const recovered =
    rollback?.state === "recovered" ? true : rollback?.state === "not_recovered" ? false : row.recovered;
  const [tone, text] = rollback?.state === "running" ? ["wait", "Rolling back"] : outcome({ ...row, recovered });
  const match = suspect(incident);
  const steps = stages({ incident, events, job, rollback, fix });
  const time = (key) => steps.find((s) => s.key === key).at;
  const recoveryMs = time("recovered") !== null && time("failed") !== null ? time("recovered") - time("failed") : null;
  const errors = events.filter(isError);
  const flow = activity(events, incident.time_window);
  const requests = flow.bins.reduce((sum, b) => sum + b.ok + b.bad, 0),
    failed = flow.bins.reduce((sum, b) => sum + b.bad, 0);
  const isRequests = flow.kind === "requests";
  const deployed = time("deployed");
  const mark =
    deployed !== null && deployed >= flow.start && deployed <= flow.end
      ? { at: deployed, position: (deployed - flow.start) / flow.step, label: `${match.deployment.version} deployed` }
      : null;
  const speeds = paint(latency(events)),
    load = paint(serverLoad(events));
  const causes = hypotheses(incident),
    split = analysisSplit(incident),
    used = tokens(incident);
  const cited = new Set(
    [...(report?.evidence || []), ...(incident.causal_chain || []).flatMap((c) => c.evidence || [])]
      .map((e) => e.reference_id)
      .concat((incident.timeline || []).flatMap((t) => t.event_ids || [])),
  );
  const load100 = (v) => `${Number(v.toFixed(1))}%`;
  return (
    <>
      <div className="page-head incident-head">
        <div>
          <p className="over">
            <Status tone={tone}>{text}</Status>
            {row.at !== null && `${day(row.at)}, ${clock(row.at)}`}
          </p>
          <h1>{row.title}</h1>
        </div>
        <div className="head-actions">
          <a className="quiet" href={`/ui/#/incidents/${encodeURIComponent(id)}`}>
            Full report
          </a>
          <button
            type="button"
            className="button"
            disabled={!repair.data && !repair.error}
            onClick={() =>
              printReport(
                `RootTrace ${row.service || "incident"} ${new Date(row.at ?? Date.now()).toLocaleDateString("en-CA")}`,
              )
            }
          >
            Download PDF
          </button>
        </div>
      </div>
      <p className="paper-only">
        The cause is the AI’s best explanation of the log records below. It is not a confirmed fact. Fixes need an
        engineer’s approval.
      </p>
      <div className="tiles">
        <Tile
          label="Root cause"
          value={row.service || "Not found"}
          detail={row.explained ? layerName(row.layer) : "Needs an engineer"}
        />
        <Tile label="Confidence" value={percent(row.confidence)} detail="As scored by the AI" />
        <Tile
          label={isRequests ? "Failed requests" : "Error records"}
          value={isRequests ? failed : errors.length}
          detail={isRequests ? `of ${requests} at ${flow.service}, server errors` : `of ${events.length} log records`}
          tone={failed || errors.length ? "bad" : ""}
        />
        <Tile
          label="Analysis time"
          value={duration(row.analysisMs)}
          detail={used ? `${used.toLocaleString()} tokens` : "Not recorded"}
        />
        <Tile
          label="Time to recover"
          value={duration(recoveryMs)}
          detail={recoveryMs === null ? "No proven recovery" : "From the first error"}
          tone={recoveryMs === null ? "" : "good"}
        />
      </div>
      <div className="grid story">
        <ServiceMap incident={incident} events={events} />
        <IncidentTrace steps={steps} />
      </div>
      <div className="grid two-one">
        <div className="stack">
          <Card
            title={isRequests ? `Requests at ${flow.service}` : "Log records over time"}
            note={flow.step ? `Per ${duration(flow.step)}` : ""}
            legend={
              <Legend
                items={[
                  { name: isRequests ? "No server error" : "Other records", color: "var(--s1)" },
                  { name: isRequests ? "Server error" : "Errors", color: "var(--bad)" },
                ]}
              />
            }
            columns={["Time", isRequests ? "No server error" : "Other records", isRequests ? "Server error" : "Errors"]}
            rows={flow.bins.filter((b) => b.ok || b.bad).map((b) => [clock(b.at, true), b.ok, b.bad])}
          >
            {flow.bins.length ? (
              <Columns
                label={
                  isRequests
                    ? "Requests with and without a server error over time"
                    : "Error and other log records over time"
                }
                height={260}
                integers
                mark={mark}
                items={flow.bins.map((b) => ({
                  key: b.at,
                  label: clock(b.at, flow.step < 30_000),
                  title: clock(b.at, true),
                  parts: [
                    { name: isRequests ? "Server error" : "Errors", value: b.bad, color: "var(--bad)" },
                    { name: isRequests ? "No server error" : "Other records", value: b.ok, color: "var(--s1)" },
                  ],
                }))}
              />
            ) : (
              <Empty title="No records with a time" />
            )}
          </Card>
          {(speeds.length > 0 || load.length > 0) && (
            <div className="grid halves">
              {speeds.length > 0 && (
                <Card
                  title="Response time"
                  note="95th percentile"
                  legend={<Legend items={speeds} />}
                  columns={["Time", "Service", "Response time"]}
                  rows={pointRows(speeds, duration)}
                >
                  <Lines
                    label="Response time per service"
                    series={speeds}
                    start={flow.start}
                    end={flow.end}
                    format={duration}
                    mark={mark}
                  />
                </Card>
              )}
              {load.length > 0 && (
                <Card
                  title="Server load"
                  note="Percent used"
                  legend={<Legend items={load} />}
                  columns={["Time", "Metric", "Used"]}
                  rows={pointRows(load, load100)}
                >
                  <Lines
                    label="Server CPU and memory"
                    series={load}
                    start={flow.start}
                    end={flow.end}
                    max={100}
                    format={load100}
                    mark={mark}
                  />
                </Card>
              )}
            </div>
          )}
          {match && <Commit match={match} />}
          <div className="grid halves">
            {report?.remediations?.length > 0 && (
              <Card title="Next steps" note="Suggested by the AI">
                <ol className="next">
                  {report.remediations.slice(0, 4).map((r, i) => (
                    <li key={i}>{r.action}</li>
                  ))}
                </ol>
              </Card>
            )}
            {split && (
              <Card
                title="Where the analysis time went"
                columns={["Step", "Time"]}
                rows={split.map((p) => [p.label, duration(p.value)])}
              >
                <Split parts={split.map((p, i) => ({ ...p, color: COLORS[i] }))} format={duration} />
              </Card>
            )}
          </div>
        </div>
        <div className="stack">
          <Card title="Recovery">
            {repair.data ? (
              <Recovery id={encodeURIComponent(id)} rollback={rollback} fix={fix} refresh={repair.refresh} />
            ) : repair.error ? (
              <Failure error={repair.error} retry={repair.refresh} />
            ) : (
              <>
                <Loading />
                <p className="center">
                  <small>Asking the shop on AWS. This can take a few seconds.</small>
                </p>
              </>
            )}
          </Card>
          <Card
            title="Possible causes"
            note="Confidence, as scored by the AI"
            columns={["Cause", "Layer", "Confidence", "Why"]}
            rows={causes.map((c) => [c.label, layerName(c.layer), percent(c.value), c.text])}
          >
            {causes.length ? (
              <Bars
                max={1}
                format={percent}
                items={causes.map((c) => ({
                  ...c,
                  note: c.chosen ? "Root cause" : "Less likely",
                  color: c.chosen ? "var(--s1)" : "var(--s3)",
                }))}
              />
            ) : (
              <Empty title="No cause found" />
            )}
            {row.explained && (
              <details>
                <summary>Why RootTrace thinks so</summary>
                <p>{incident.summary}</p>
                {incident.uncertainty && <p>{incident.uncertainty}</p>}
              </details>
            )}
          </Card>
          <Card
            title="Errors by service"
            columns={["Service", "Errors"]}
            rows={countBy(errors, (e) => e.service).map((r) => [r.label, r.value])}
          >
            {errors.length ? (
              <Bars items={countBy(errors, (e) => e.service)} color="var(--bad)" />
            ) : (
              <Empty title="No error records" />
            )}
          </Card>
        </div>
      </div>
      <Evidence events={events} cited={cited} />
    </>
  );
}
