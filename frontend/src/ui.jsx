import { useState } from "react";

export const percent = (value) => (value === null || value === undefined ? "—" : `${Math.round(value * 100)}%`);
export const plural = (count, word) => `${count} ${word}${count === 1 ? "" : "s"}`;

const PATHS = {
  good: "M5 12.5l4.5 4.5L19 7.5",
  bad: "M12 7v6M12 16.8v.2",
  warn: "M12 7v6M12 16.8v.2",
  wait: "M12 7v5l3 2",
  idle: "M7 12h10",
};
export function Status({ tone, children }) {
  return (
    <span className={`status ${tone}`}>
      <svg viewBox="0 0 24 24" aria-hidden="true">
        <path d={PATHS[tone]} />
      </svg>
      {children}
    </span>
  );
}

/** A chart with its plain-number twin, so every value can be read without hovering. */
export function Card({ title, note, legend, columns, rows, className = "", action, children }) {
  const [table, setTable] = useState(false);
  return (
    <section className={`card ${className}`}>
      <header>
        <div>
          <h2>{title}</h2>
          {note && <p>{note}</p>}
        </div>
        {action}
        {columns && (
          <button type="button" className="quiet" aria-pressed={table} onClick={() => setTable(!table)}>
            {table ? "Chart" : "Table"}
          </button>
        )}
      </header>
      {table ? (
        <div className="scroll">
          <table>
            <thead>
              <tr>
                {columns.map((c) => (
                  <th key={c}>{c}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((row, i) => (
                <tr key={i}>
                  {row.map((cell, j) => (
                    <td key={j}>{cell}</td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <>
          {legend}
          {children}
        </>
      )}
    </section>
  );
}

/** One number. `spark` draws one small column per incident: { key, value from 0 to 1, tone }. */
export function Tile({ label, value, detail, spark, tone = "" }) {
  return (
    <div className="tile">
      <span>{label}</span>
      <div>
        <strong className={tone}>{value}</strong>
        {spark?.length > 1 && (
          <span className="spark" aria-hidden="true">
            {spark.slice(-24).map((bar) => (
              <i key={bar.key} className={bar.tone} style={{ height: `${Math.max(10, bar.value * 100)}%` }} />
            ))}
          </span>
        )}
      </div>
      {detail && <small>{detail}</small>}
    </div>
  );
}

export const Empty = ({ title, children }) => (
  <div className="empty">
    <b>{title}</b>
    {children}
  </div>
);
export const Failure = ({ error, retry }) => (
  <div className="notice bad" role="alert">
    <div>
      <b>Could not load this.</b> {error.message}
    </div>
    {retry && (
      <button type="button" onClick={retry}>
        Try again
      </button>
    )}
  </div>
);
export const Loading = () => (
  <div className="loading" role="status">
    <i />
    <i />
    <i />
    <span className="sr">Loading</span>
  </div>
);
