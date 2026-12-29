import { useEffect, useState } from "react";
import { send } from "../api.js";
import { Empty, Status } from "../ui.jsx";

const RESULT = {
  recovered: ["good", "Recovered"],
  not_recovered: ["bad", "Not recovered"],
  blocked: ["bad", "Stopped: needs an engineer"],
  running: ["wait", "Rolling back and testing"],
  unknown: ["warn", "Result not known yet"],
  unsafe: ["warn", "Not safe to do automatically"],
  unavailable: ["warn", "Shop not reachable"],
  ready: ["wait", "Waiting for approval"],
};

function Orders({ label, codes }) {
  const saved = codes.filter((code) => code === 201).length;
  return (
    <div className="orders">
      <span>{label}</span>
      <strong>
        {saved}
        <small> of {codes.length} saved</small>
      </strong>
      <div aria-hidden="true">
        {codes.map((code, i) => (
          <i key={i} className={code === 201 ? "good" : "bad"} />
        ))}
      </div>
    </div>
  );
}

/** Two clicks and a name, because this changes the live shop or GitHub. */
function Approve({ label, confirm, path, body, onDone }) {
  const [name, setName] = useState(() => localStorage.getItem("roottrace-approver") || "");
  const [step, setStep] = useState("idle");
  const [error, setError] = useState("");
  const approve = async () => {
    setStep("sending");
    setError("");
    try {
      localStorage.setItem("roottrace-approver", name.trim());
      await send(path, { ...body, approver_name: name.trim() });
      await onDone();
    } catch (problem) {
      setError(problem.message);
    }
    setStep("idle"); // a failed attempt may be tried again
  };
  return (
    <form
      className="approve"
      onSubmit={(e) => {
        e.preventDefault();
        if (step === "confirm") approve();
        else if (name.trim()) setStep("confirm");
      }}
    >
      <label>
        Your name
        <input value={name} maxLength={100} required onChange={(e) => setName(e.target.value)} autoComplete="name" />
      </label>
      <button type="submit" className="button primary" disabled={step === "sending"}>
        {step === "sending" ? "Working…" : step === "confirm" ? confirm : label}
      </button>
      {step === "confirm" && (
        <button type="button" className="quiet" onClick={() => setStep("idle")}>
          Cancel
        </button>
      )}
      {error && (
        <p className="notice bad" role="alert">
          {error}
        </p>
      )}
    </form>
  );
}

export function Recovery({ id, rollback, fix, refresh }) {
  const busy = ["running", "unknown"].includes(rollback?.state) || fix?.state === "running";
  useEffect(() => {
    if (!busy) return undefined;
    const timer = setInterval(refresh, 3000);
    return () => clearInterval(timer);
  }, [busy, refresh]);
  if (!rollback || rollback.state === "off")
    return (
      <Empty title="Rollback is not set up">
        <p>Connect the shop&apos;s deploy tool to roll back from here.</p>
      </Empty>
    );
  const { state, detail = {} } = rollback;
  const [tone, text] = RESULT[state] || ["idle", state];
  const checks = detail.checks || [];
  const link = String(fix?.detail?.url || "").startsWith("https://github.com/") ? fix.detail.url : null;
  return (
    <div className="recovery" aria-live="polite">
      <Status tone={tone}>{text}</Status>
      {detail.orders_before && (
        <div className="before-after">
          <Orders label="Test orders before" codes={detail.orders_before} />
          {detail.orders_after && <Orders label="After the rollback" codes={detail.orders_after} />}
        </div>
      )}
      {checks.length > 0 && (
        <ul className="checks">
          {checks.map((check) => (
            <li key={check.name}>
              <Status tone={check.passed ? "good" : "bad"}>{check.name}</Status>
              <small>{check.detail}</small>
            </li>
          ))}
        </ul>
      )}
      {state !== "recovered" && detail.message && <p className="notice">{detail.message}</p>}
      {["ready", "blocked"].includes(state) && detail.change && (
        <Approve
          key={state}
          label={`Roll back ${detail.change.version}`}
          confirm={`Yes, undo ${detail.change.version} now`}
          path={`/incidents/${id}/rollback`}
          body={{ version: detail.change.version }}
          onDone={refresh}
        />
      )}
      {rollback.approved_by && <small>Rollback approved by {rollback.approved_by}</small>}
      {fix?.state === "opened" && (
        <p className="notice good">
          {link ? (
            <a href={link} target="_blank" rel="noopener noreferrer">
              Fix pull request #{fix.detail.number}
            </a>
          ) : (
            "Fix pull request opened"
          )}{" "}
          takes the bad change out of the code.
        </p>
      )}
      {fix?.state === "running" && <Status tone="wait">Opening the fix pull request</Status>}
      {fix?.state === "failed" && (
        <p className="notice bad" role="alert">
          {fix.detail?.message}
        </p>
      )}
      {["ready", "failed"].includes(fix?.state) && (
        <Approve
          key={`fix-${fix.state}`}
          label="Open the fix on GitHub"
          confirm="Yes, open the pull request"
          path={`/incidents/${id}/fix-pull-request`}
          body={{}}
          onDone={refresh}
        />
      )}
    </div>
  );
}
