import { useEffect, useRef, useState } from "react";
import { api } from "../api.js";
import { duration, ms } from "../model.js";
import { Card, Status, Tile } from "../ui.jsx";

const STEPS = ["Uploaded", "Queued", "Analyzing", "Report ready"];
const working = (job) => job && ["queued", "running"].includes(job.status);

export default function Analyze({ run, setRun, onFinished }) {
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [over, setOver] = useState(false);
  const [now, setNow] = useState(Date.now);
  const input = useRef(null);
  const job = run?.job;

  useEffect(() => {
    if (!working(job)) return undefined;
    let stopped = false;
    let timer;
    const check = async () => {
      setNow(Date.now());
      try {
        const next = await api(`/analysis-jobs/${job.job_id}`);
        let incident = null;
        if (stopped) return;
        if (!working(next)) {
          const found = (await api(`/analysis-jobs/${job.job_id}/artifacts`)).filter((a) => a.kind === "incident");
          incident =
            (found.find((a) => a.payload.analysis_outcome === "rca_reported") || found[0])?.artifact_id || null;
          onFinished();
        }
        if (stopped) return;
        setError("");
        setRun((old) => (old?.job?.job_id === next.job_id ? { ...old, job: next, incident } : old));
      } catch (problem) {
        if (stopped) return;
        setError(problem.message);
        timer = setTimeout(check, 2000);
      }
    };
    timer = setTimeout(check, 2000); // a new answer changes `job`, which starts the next wait
    return () => {
      stopped = true;
      clearTimeout(timer);
    };
  }, [job, onFinished, setRun]);

  const attempt = async (action) => {
    setBusy(true);
    setError("");
    try {
      await action();
    } catch (problem) {
      setError(problem.message);
    } finally {
      setBusy(false);
    }
  };
  const upload = (file) =>
    attempt(async () => {
      const body = new FormData();
      body.append("file", file, file.name);
      setRun({ dataset: await api("/datasets", { method: "POST", body }), job: null });
    });
  const sample = () =>
    attempt(async () => {
      const response = await fetch("/ui/sample.jsonl");
      if (!response.ok) throw new Error("The sample file could not be loaded.");
      const body = new FormData();
      body.append(
        "file",
        new File([await response.text()], "redis_vm_cpu_incident.jsonl", { type: "application/json" }),
      );
      setRun({ dataset: await api("/datasets", { method: "POST", body }), job: null });
    });
  const start = () =>
    attempt(async () => {
      const next = await api(`/datasets/${run.dataset.dataset_id}/analysis`, { method: "POST" });
      setNow(Date.now());
      setRun({ ...run, job: next });
    });
  const retry = () =>
    attempt(async () => {
      const next = await api(`/analysis-jobs/${job.job_id}/retry`, { method: "POST" });
      setNow(Date.now());
      setRun({ ...run, job: next });
    });

  const at = !job ? 0 : job.status === "queued" ? 1 : job.status === "running" ? 2 : 3;
  const failed = job && ["failed", "cancelled"].includes(job.status);
  const checked = run?.dataset.validation || {};
  return (
    <>
      <div className="page-head">
        <h1>Run an analysis</h1>
      </div>
      {error && (
        <p className="notice bad" role="alert">
          {error}
        </p>
      )}
      {!run ? (
        <div className="grid two-one">
          <Card title="Your logs" note="JSON or JSONL">
            <button
              type="button"
              className={`drop ${over ? "over" : ""}`}
              disabled={busy}
              onClick={() => input.current.click()}
              onDragOver={(e) => {
                e.preventDefault();
                setOver(true);
              }}
              onDragLeave={() => setOver(false)}
              onDrop={(e) => {
                e.preventDefault();
                setOver(false);
                if (e.dataTransfer.files[0]) upload(e.dataTransfer.files[0]);
              }}
            >
              <b>{busy ? "Uploading…" : "Drop a file here, or choose one"}</b>
              <span>Logs and metrics from one incident</span>
            </button>
            <input
              ref={input}
              type="file"
              accept=".json,.jsonl"
              hidden
              onChange={(e) => {
                if (e.target.files[0]) upload(e.target.files[0]);
                e.target.value = "";
              }}
            />
          </Card>
          <Card title="Sample incident" note="Made-up data">
            <p>A Redis cache slows down because its server runs out of CPU.</p>
            <button type="button" className="button" disabled={busy} onClick={sample}>
              Use the sample
            </button>
          </Card>
        </div>
      ) : (
        <Card title={run.dataset.filename}>
          <ol className="progress">
            {STEPS.map((name, i) => (
              <li
                key={name}
                className={failed && i === at ? "bad" : i < at || at === 3 ? "done" : i === at ? "now" : ""}
              >
                {failed && i === at ? `Analysis ${job.status}` : name}
              </li>
            ))}
          </ol>
          <div className="facts">
            <Tile label="Records" value={checked.record_count ?? "—"} />
            <Tile label="Format" value={String(checked.format || "—").toUpperCase()} />
            <Tile
              label="Time"
              value={
                job
                  ? duration(
                      (working(job) ? Math.max(now, ms(job.created_at)) : ms(job.updated_at)) - ms(job.created_at),
                    )
                  : "—"
              }
            />
          </div>
          {failed && job.error && <p className="notice bad">{job.error}</p>}
          <div className="actions">
            {!job && (
              <button type="button" className="button primary" disabled={busy} onClick={start}>
                Start analysis
              </button>
            )}
            {working(job) && <Status tone="wait">The agents are working</Status>}
            {failed && (
              <button type="button" className="button primary" disabled={busy} onClick={retry}>
                Try again
              </button>
            )}
            {["completed", "partial"].includes(job?.status) && (
              <a className="button primary" href={run.incident ? `#/incidents/${run.incident}` : "#/history"}>
                Open the result
              </a>
            )}
            {job?.status === "partial" && <Status tone="warn">Some incidents could not be analyzed</Status>}
            {!working(job) && (
              <button type="button" className="quiet" disabled={busy} onClick={() => setRun(null)}>
                Use another file
              </button>
            )}
          </div>
        </Card>
      )}
    </>
  );
}
