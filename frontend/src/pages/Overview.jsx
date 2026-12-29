import { useState } from "react";
import { api, useLoad } from "../api.js";
import { Bars, clock, Columns, day, Legend } from "../charts.jsx";
import { countBy, duration, headline, layerName, stages, totals, within } from "../model.js";
import { IncidentTrace, ServiceMap } from "../Story.jsx";
import { Card, Empty, Failure, Loading, percent, plural, Status, Tile } from "../ui.jsx";

const PERIODS = [
  [1, "24 hours"],
  [7, "7 days"],
  [0, "All"],
];
const open = (id) => {
  location.hash = `#/incidents/${id}`;
};

export function outcome(row) {
  if (row.recovered) return ["good", "Recovered"];
  if (row.recovered === false) return ["bad", "Not recovered"];
  if (row.healthy) return ["good", "No problem found"];
  return row.explained ? ["warn", "Cause found"] : ["bad", "Not explained"];
}

export function IncidentTable({ rows }) {
  return (
    <div className="scroll">
      <table className="incidents">
        <thead>
          <tr>
            <th>Incident</th>
            <th>Service</th>
            <th>Result</th>
            <th className="num">Confidence</th>
            <th className="num">Analysis</th>
            <th className="num">Recovery</th>
            <th className="num">When</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => {
            const [tone, text] = outcome(row);
            return (
              <tr key={row.id} onClick={() => open(row.id)}>
                <td>
                  <a href={`#/incidents/${row.id}`} title={row.title} onClick={(e) => e.stopPropagation()}>
                    {row.title}
                  </a>
                </td>
                <td>
                  {row.service || "—"}
                  <small>{layerName(row.layer)}</small>
                </td>
                <td>
                  <Status tone={tone}>{text}</Status>
                </td>
                <td className="num">{percent(row.confidence)}</td>
                <td className="num">{duration(row.analysisMs)}</td>
                <td className="num">{duration(row.recoveryMs)}</td>
                <td className="num">
                  {row.at === null ? (
                    "—"
                  ) : (
                    <>
                      {clock(row.at)}
                      <small>{day(row.at)}</small>
                    </>
                  )}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function Latest({ rows, artifacts }) {
  const row = headline(rows);
  const incident = artifacts.find((a) => a.artifact_id === row.id);
  const story = useLoad(async () => {
    // The page still helps when the shop or one of these answers is not available.
    const quiet = (path) => api(path).catch(() => null);
    const [job, saved, rollback, fix] = await Promise.all([
      quiet(`/analysis-jobs/${incident.job_id}`),
      quiet(`/analysis-jobs/${incident.job_id}/artifacts`),
      quiet(`/incidents/${row.id}/rollback`),
      quiet(`/incidents/${row.id}/fix-pull-request`),
    ]);
    const own = new Set(incident.payload.event_ids || []);
    const events = (saved || []).filter((a) => a.kind === "event" && own.has(a.payload.event_id)).map((a) => a.payload);
    return { job, rollback, fix, events };
  }, row.id);
  const [tone, text] = outcome(row);
  return (
    <>
      <section className={`banner ${tone}`}>
        <Status tone={tone}>{text}</Status>
        <div>
          <h2>{row.title}</h2>
          <p>
            {row.service || "No service found"}
            {row.at !== null && `, ${day(row.at)} ${clock(row.at)}`}
            {row.related > 0 && `, ${plural(row.related, "more incident")} from the same commit`}
          </p>
        </div>
        <a className="button" href={`#/incidents/${row.id}`}>
          Open incident
        </a>
      </section>
      {story.data ? (
        <div className="grid story">
          <ServiceMap incident={incident.payload} events={story.data.events} />
          <IncidentTrace steps={stages({ incident: incident.payload, ...story.data })} />
        </div>
      ) : (
        <section className="card">
          <Loading />
        </section>
      )}
    </>
  );
}

export default function Overview({ data }) {
  const [days, setDays] = useState(7);
  if (data.error && !data.data) return <Failure error={data.error} retry={data.refresh} />;
  if (!data.data) return <Loading />;
  const { rows: every, artifacts, history, loadedAt } = data.data;
  const rows = within(every, days, loadedAt);
  const sum = totals(rows, days ? null : history?.fixes);
  const spark = (value) =>
    [...rows].reverse().map((r) => ({ key: r.id, value: value(r), tone: r.explained ? "" : "bad" }));
  const timed = rows.filter((r) => r.analysisMs !== null).reverse();
  const typical = sum.analysisMs;
  const services = countBy(
    rows.filter((r) => r.explained),
    (r) => r.service,
  );
  const layers = countBy(
    rows.filter((r) => r.explained),
    (r) => layerName(r.layer),
  );
  return (
    <>
      <div className="page-head">
        <h1>Overview</h1>
        <div className="segments" role="group" aria-label="Period">
          {PERIODS.map(([value, name]) => (
            <button type="button" key={value} aria-pressed={days === value} onClick={() => setDays(value)}>
              {name}
            </button>
          ))}
        </div>
      </div>
      {!rows.length ? (
        <Empty title={every.length ? "No incidents in this period" : "No incidents yet"}>
          <p>
            {every.length
              ? "Choose a longer period to see earlier ones."
              : "Upload logs, or let the CloudWatch watcher send them when orders fail."}
          </p>
          <a className="button" href="#/analyze">
            Run an analysis
          </a>
        </Empty>
      ) : (
        <>
          <div className="tiles">
            <Tile
              label="Incidents"
              value={sum.incidents}
              detail={`${sum.records.toLocaleString()} log records read`}
              spark={spark((r) => r.records / Math.max(...rows.map((x) => x.records)))}
            />
            <Tile
              label="Cause found"
              value={percent(sum.explained / sum.incidents)}
              detail={`${sum.explained} of ${sum.incidents}`}
              spark={spark((r) => (r.explained ? 1 : 0.4))}
            />
            <Tile
              label="Typical analysis time"
              value={duration(sum.analysisMs)}
              detail="Median, cause found"
              spark={spark((r) => (r.analysisMs || 0) / Math.max(...rows.map((x) => x.analysisMs || 1)))}
            />
            <Tile
              label="Average confidence"
              value={percent(sum.confidence)}
              detail="As scored by the AI"
              spark={spark((r) => r.confidence || 0)}
            />
            <Tile
              label="Rollbacks that worked"
              value={sum.tried ? `${sum.recovered} of ${sum.tried}` : "—"}
              detail={sum.tried ? "Proved with test orders" : "None tried"}
              tone={sum.tried && sum.recovered === sum.tried ? "good" : ""}
            />
          </div>
          <Latest rows={rows} artifacts={artifacts} />
          <Card
            title="Recent incidents"
            action={
              <a className="quiet" href="#/history">
                See all
              </a>
            }
          >
            <IncidentTable rows={rows.slice(0, 6)} />
          </Card>
          <div className="grid two-one overview-charts">
            <Card
              title="Analysis time"
              note={
                timed.length < rows.length
                  ? `${timed.length} of ${rows.length} incidents recorded a time`
                  : "Per incident, oldest first"
              }
              columns={["Incident", "Result", "Analysis time"]}
              rows={timed.map((r) => [r.title, r.explained ? "Cause found" : "Not explained", duration(r.analysisMs)])}
              legend={
                <Legend
                  items={[
                    { name: "Cause found", color: "var(--s1)" },
                    ...(timed.some((r) => !r.explained) ? [{ name: "Not explained", color: "var(--bad)" }] : []),
                    ...(typical === null
                      ? []
                      : [{ name: `Median ${duration(typical)}`, color: "var(--soft)", dash: true }]),
                  ]}
                />
              }
            >
              {timed.length ? (
                <Columns
                  label="Analysis time per incident"
                  height={250}
                  format={duration}
                  axisFormat={(v) => `${v / 1000} s`}
                  onPick={(item) => open(item.key)}
                  reference={typical === null ? undefined : { value: typical }}
                  items={timed.map((r, i) => ({
                    key: r.id,
                    label: r.at === null ? "" : i && day(timed[i - 1].at) === day(r.at) ? clock(r.at) : day(r.at),
                    title: `${day(r.at)}, ${clock(r.at)}`,
                    parts: [
                      {
                        name: r.explained ? "Cause found" : "Not explained",
                        value: r.analysisMs,
                        color: r.explained ? "var(--s1)" : "var(--bad)",
                      },
                    ],
                  }))}
                />
              ) : (
                <Empty title="No times recorded">
                  <p>Older incidents did not save how long the analysis took.</p>
                </Empty>
              )}
            </Card>
            <Card
              title="Where failures start"
              note="Explained incidents"
              columns={["Service or layer", "Incidents"]}
              rows={[...services, ...layers].map((r) => [r.label, r.value])}
            >
              {services.length ? (
                <>
                  <h3>By service</h3>
                  <Bars items={services.slice(0, 5)} />
                  <h3>By layer</h3>
                  <Bars items={layers} />
                </>
              ) : (
                <Empty title="No causes found yet" />
              )}
            </Card>
          </div>
        </>
      )}
    </>
  );
}
