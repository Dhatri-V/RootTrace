import { clock } from "./charts.jsx";
import { duration } from "./model.js";

/** The incident as one line: from the bad deployment, through the failure, to the fix. */
export default function Trace({ steps }) {
  const known = steps.filter((step) => step.at !== null);
  const last = steps.findLastIndex((step) => step.at !== null);
  if (!known.length) return null;
  return (
    <ol className="trace" style={{ "--steps": steps.length }}>
      {steps.map((step, i) => (
        <li key={step.key} className={step.at === null ? (i < last ? "missing" : "ahead") : step.tone}>
          <span className="gap">{step.gap !== null ? `+${duration(step.gap)}` : ""}</span>
          <i />
          <b>{step.name}</b>
          <time>{step.at !== null ? clock(step.at, true) : i < last ? "Not recorded" : "Not yet"}</time>
        </li>
      ))}
    </ol>
  );
}
