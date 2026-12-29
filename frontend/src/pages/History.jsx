import { useState } from "react";
import { Bars } from "../charts.jsx";
import { duration, layerName } from "../model.js";
import { Card, Empty, Failure, Loading, percent, plural } from "../ui.jsx";
import { IncidentTable } from "./Overview.jsx";

export default function History({ data }) {
  const [text, setText] = useState("");
  if (data.error && !data.data) return <Failure error={data.error} retry={data.refresh} />;
  if (!data.data) return <Loading />;
  const { rows, history } = data.data;
  const words = text.trim().toLowerCase();
  const found = rows.filter(
    (r) => !words || `${r.title} ${r.service} ${layerName(r.layer)}`.toLowerCase().includes(words),
  );
  return (
    <>
      <div className="page-head">
        <h1>Incidents</h1>
        <input
          type="search"
          value={text}
          onChange={(e) => setText(e.target.value)}
          placeholder="Search errors or services"
          aria-label="Search incidents"
        />
      </div>
      {history && history.incidents > 0 && !words && (
        <div className="grid halves">
          <Card
            title="What keeps failing"
            note={`${history.explained} explained of ${history.incidents}`}
            columns={["Error", "Service", "Incidents"]}
            rows={history.causes.map((c) => [c.error || "Unknown", c.service || "—", c.incidents])}
          >
            {history.causes.length ? (
              <Bars
                items={history.causes.slice(0, 5).map((c) => ({
                  label: (c.error || "Unknown error").replaceAll("#", "…"),
                  note: `${c.service || "unknown"} · ${layerName(c.layer)}`,
                  value: c.incidents,
                }))}
              />
            ) : (
              <Empty title="No causes found yet" />
            )}
          </Card>
          <Card title="Which fixes worked" note="Proved with real test orders">
            {history.fixes.length ? (
              history.fixes.map((f) => (
                <div className="fix-row" key={`${f.fix}-${f.error}`}>
                  <strong>
                    {f.recovered}
                    <span> of {f.tried}</span>
                  </strong>
                  <div>
                    <b>{f.fix}</b>
                    <p>{f.error || "Unknown error"}</p>
                    <div className="meter good">
                      <i style={{ width: percent(f.recovered / f.tried) }} />
                    </div>
                    <small>
                      {f.recovery_seconds === null
                        ? "Recovery time not recorded"
                        : `${duration(f.recovery_seconds * 1000)} from first error to recovery (${plural(f.timed, "incident")} timed)`}
                    </small>
                  </div>
                </div>
              ))
            ) : (
              <Empty title="No rollback tried yet">
                <p>Approve one on an incident page and its result appears here.</p>
              </Empty>
            )}
          </Card>
        </div>
      )}
      <Card title={plural(found.length, "incident")}>
        {found.length ? (
          <IncidentTable rows={found} />
        ) : (
          <Empty title="Nothing matches">
            <p>Try a service name such as orders.</p>
          </Empty>
        )}
      </Card>
    </>
  );
}
