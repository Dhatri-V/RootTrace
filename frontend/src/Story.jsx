import { clock } from "./charts.jsx";
import { duration, serviceMap, trace } from "./model.js";
import { Card, Empty, percent } from "./ui.jsx";

const R = 40;
const AROUND = 2 * Math.PI * R;

function Node({ node }) {
  const share = node.requests ? node.failed / node.requests : null;
  const bad = share === null ? (node.errors ? 1 : 0) : share;
  return (
    <div className={`node ${node.root ? "root" : ""}`}>
      <svg
        viewBox="0 0 96 96"
        role="img"
        aria-label={`${node.name}: ${node.failed} of ${node.requests} requests failed`}
      >
        <circle cx="48" cy="48" r={R} className={node.requests || node.errors ? "ring" : "ring idle"} />
        {bad > 0 && (
          <circle
            cx="48"
            cy="48"
            r={R}
            className="ring bad"
            strokeDasharray={`${bad * AROUND} ${AROUND}`}
            transform="rotate(-90 48 48)"
          />
        )}
        <text x="48" y="50" className="big">
          {share === null ? node.errors : percent(share)}
        </text>
        <text x="48" y="64">
          {share === null ? "errors" : "failed"}
        </text>
      </svg>
      <b>{node.name}</b>
      <small>{node.slowestMs === null ? "No timings" : `${duration(node.slowestMs)} p95`}</small>
      {node.root && <span className="root-tag">Root cause</span>}
    </div>
  );
}

/** The affected services as a map: rings show the share of failed requests, the frame is their server. */
export function ServiceMap({ incident, events }) {
  const { nodes, host } = serviceMap(incident, events);
  return (
    <Card
      title="Service map"
      note="Highest values during the incident"
      columns={["Service", "Requests", "Failed", "Error records", "Slowest p95"]}
      rows={nodes.map((n) => [n.name, n.requests, n.failed, n.errors, duration(n.slowestMs)])}
    >
      <div className={`host ${host ? "" : "none"} ${host?.root ? "root" : ""}`}>
        {host && (
          <p>
            <b>Server</b> <code>{host.name}</code>
            {host.load.map((l) => (
              <span key={l.name}>
                {l.name} {Math.round(l.value)}%
              </span>
            ))}
            {host.root && <span className="root-tag">Root cause</span>}
          </p>
        )}
        <div className="nodes">
          {nodes.length ? (
            nodes.map((node, i) => [
              <Node key={node.name} node={node} />,
              node.calls && (
                <div key={`${node.name}-calls`} className={`edge ${nodes[i + 1].failed ? "bad" : ""}`}>
                  <span>{nodes[i + 1].requests ? `${nodes[i + 1].requests} calls` : "calls"}</span>
                </div>
              ),
            ])
          ) : (
            <Empty title="No service in these records" />
          )}
        </div>
      </div>
    </Card>
  );
}

/** The incident as a trace, from the bad deployment to the fix, with every stretch on one time axis. */
export function IncidentTrace({ steps }) {
  const found = trace(steps);
  const next = steps.filter(
    (step) => step.at === null && steps.indexOf(step) > steps.findLastIndex((s) => s.at !== null),
  );
  const rows = steps.map((s) => [
    s.name,
    s.at === null ? "—" : clock(s.at, true),
    s.gap === null ? "—" : duration(s.gap),
  ]);
  if (!found)
    return (
      <Card title="Incident trace">
        <Empty title="Not enough times recorded" />
      </Card>
    );
  const { start, end, spans, outage } = found;
  const at = (time) => ((time - start) / (end - start)) * 100;
  const bar = (from, to) => ({ left: `${at(from)}%`, width: `${at(to) - at(from)}%` });
  return (
    <Card
      title="Incident trace"
      note={`${duration(end - start)} from the first to the last step`}
      columns={["Step", "Time", "After the step before"]}
      rows={rows}
    >
      <ol className="trace">
        {outage && (
          <li className="outage">
            <b>{outage.over ? "Shop failing" : "Shop failing, not recovered yet"}</b>
            <span className="track">
              <i className="bad" style={bar(outage.from, outage.to)} />
            </span>
            <strong>{duration(outage.to - outage.from)}</strong>
          </li>
        )}
        {spans.map((span) => (
          <li key={span.key} title={`${clock(span.from, true)} to ${clock(span.to, true)}`}>
            <b>{span.label}</b>
            <span className="track">
              <i className={span.tone} style={bar(span.from, span.to)} />
            </span>
            <strong>{duration(span.to - span.from)}</strong>
          </li>
        ))}
        {next.map((step) => (
          <li key={step.key} className="ahead">
            <b>{step.name}</b>
            <span className="track" />
            <strong>Not yet</strong>
          </li>
        ))}
        <li className="ticks" aria-hidden="true">
          <b />
          <span className="track">
            <time>{clock(start, true)}</time>
            <time>{clock((start + end) / 2, true)}</time>
            <time>{clock(end, true)}</time>
          </span>
          <strong />
        </li>
      </ol>
    </Card>
  );
}
