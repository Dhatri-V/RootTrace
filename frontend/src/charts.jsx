import { useEffect, useId, useRef, useState } from "react";

export const clock = (at, seconds = false) =>
  new Date(at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", ...(seconds && { second: "2-digit" }) });
export const day = (at) => new Date(at).toLocaleDateString([], { day: "numeric", month: "short" });

function useWidth() {
  const ref = useRef(null);
  const [width, setWidth] = useState(0);
  useEffect(() => {
    const observer = new ResizeObserver(([entry]) => setWidth(Math.floor(entry.contentRect.width)));
    observer.observe(ref.current);
    return () => observer.disconnect();
  }, []);
  return [ref, width];
}

/** Round axis steps that cover the largest value. */
function ticks(max, count = 4) {
  const raw = (max || 1) / count;
  const power = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map((n) => n * power).find((n) => n >= raw);
  return Array.from({ length: Math.ceil((max || 1) / step - 1e-9) + 1 }, (_, i) => Number((i * step).toPrecision(6)));
}

function Tooltip({ x, width, title, rows }) {
  const side = x > width / 2 ? { right: width - x + 12 } : { left: x + 12 };
  return (
    <div className="tip" style={side} role="status">
      <b>{title}</b>
      {rows.map((row) => (
        <div key={row.name}>
          <i style={{ background: row.color }} />
          {row.name}
          <span>{row.value}</span>
        </div>
      ))}
    </div>
  );
}

export const Legend = ({ items }) => (
  <ul className="legend">
    {items.map((item) => (
      <li key={item.name}>
        <i style={{ background: item.color }} />
        {item.name}
      </li>
    ))}
  </ul>
);

const LEFT = 46,
  RIGHT = 12,
  TOP = 22,
  BOTTOM = 26;

/**
 * Columns from one baseline. Each item is { key, label, title, parts: [{ name, value, color }] }.
 * `mark` draws a vertical line at a position between items; `reference` a horizontal one at a value.
 */
export function Columns({
  items,
  height = 240,
  format = String,
  axisFormat = format,
  label,
  mark,
  reference,
  onPick,
  integers = false,
}) {
  const [ref, width] = useWidth();
  const [active, setActive] = useState(null);
  const total = (item) => item.parts.reduce((sum, part) => sum + part.value, 0);
  const most = Math.max(...items.map(total), reference?.value || 0);
  const scale = ticks(integers ? Math.max(most, 4) : most).filter((t) => !integers || Number.isInteger(t));
  const top = scale.at(-1);
  const plot = Math.max(0, width - LEFT - RIGHT);
  const slot = plot / items.length;
  const bar = Math.max(2, Math.min(24, slot - 2));
  const y = (value) => TOP + (height - TOP - BOTTOM) * (1 - value / top);
  const every = Math.max(1, Math.ceil(items.length / Math.max(1, Math.floor(plot / 74))));
  const shown = active === null ? null : items[active];
  const markX = mark ? LEFT + mark.position * slot : 0;
  return (
    <div className="chart" ref={ref} style={{ height }} onMouseLeave={() => setActive(null)}>
      {width > 0 && (
        <svg width={width} height={height} role={onPick ? "group" : "img"} aria-label={label}>
          {scale.map((t) => (
            <g key={t}>
              <line x1={LEFT} x2={width - RIGHT} y1={y(t)} y2={y(t)} className={t ? "grid" : "axis"} />
              <text x={LEFT - 8} y={y(t) + 4} textAnchor="end">
                {axisFormat(t)}
              </text>
            </g>
          ))}
          {items.map((item, i) => {
            let base = 0;
            const last = item.parts.findLastIndex((part) => part.value > 0);
            return (
              <g key={item.key} opacity={active === null || active === i ? 1 : 0.45}>
                {item.parts.map((part, p) => {
                  if (!part.value) return null;
                  const x = LEFT + i * slot + (slot - bar) / 2,
                    end = y(base + part.value),
                    start = y(base) - (base ? 2 : 0);
                  base += part.value;
                  const h = Math.max(1, start - end),
                    r = p === last ? Math.min(4, h, bar / 2) : 0;
                  return (
                    <path
                      key={part.name}
                      fill={part.color}
                      d={`M${x} ${end + h}V${end + r}Q${x} ${end} ${x + r} ${end}H${x + bar - r}Q${x + bar} ${end} ${x + bar} ${end + r}V${end + h}Z`}
                    />
                  );
                })}
                {i % every === 0 && (
                  <text x={LEFT + (i + 0.5) * slot} y={height - 8} textAnchor="middle">
                    {item.label}
                  </text>
                )}
              </g>
            );
          })}
          {reference && (
            <g>
              <line
                x1={LEFT}
                x2={width - RIGHT}
                y1={y(reference.value)}
                y2={y(reference.value)}
                className="reference"
              />
              <text className="strong" x={width - RIGHT} y={y(reference.value) - 6} textAnchor="end">
                {reference.label}
              </text>
            </g>
          )}
          {mark && (
            <g>
              <line x1={markX} x2={markX} y1={TOP - 6} y2={height - BOTTOM} className="reference" />
              <text
                className="strong"
                x={markX + (markX > width / 2 ? -6 : 6)}
                y={TOP - 8}
                textAnchor={markX > width / 2 ? "end" : "start"}
              >
                {mark.label}
              </text>
            </g>
          )}
          {items.map((item, i) => (
            <rect
              key={item.key}
              x={LEFT + i * slot}
              y={TOP}
              width={slot}
              height={height - TOP - BOTTOM}
              fill="transparent"
              className={onPick ? "pick" : ""}
              onMouseEnter={() => setActive(i)}
              onClick={onPick && (() => onPick(item))}
              {...(onPick && {
                tabIndex: 0,
                role: "link",
                "aria-label": `${item.title}: ${format(total(item))}`,
                onFocus: () => setActive(i),
                onBlur: () => setActive(null),
                onKeyDown: (e) => e.key === "Enter" && onPick(item),
              })}
            />
          ))}
        </svg>
      )}
      {shown && (
        <Tooltip
          x={LEFT + (active + 0.5) * slot}
          width={width}
          title={shown.title}
          rows={shown.parts
            .filter((p) => p.value || shown.parts.length < 3)
            .map((p) => ({ ...p, value: format(p.value) }))}
        />
      )}
    </div>
  );
}

/** Lines over time on one axis. Each series is { name, color, points: [{ at, value }] }. */
export function Lines({ series, start, end, height = 200, format = String, label, mark, max }) {
  const [ref, width] = useWidth();
  const [at, setAt] = useState(null);
  const clip = useId();
  const all = series.flatMap((s) => s.points);
  const scale = max ? [0, max / 4, max / 2, (max * 3) / 4, max] : ticks(Math.max(...all.map((p) => p.value)));
  const span = Math.max(1, end - start);
  const x = (time) => LEFT + ((time - start) / span) * Math.max(0, width - LEFT - RIGHT);
  const y = (value) => TOP + (height - TOP - BOTTOM) * (1 - value / scale.at(-1));
  const move = (event) => {
    const time =
      start +
      ((event.clientX - event.currentTarget.getBoundingClientRect().left - LEFT) / Math.max(1, width - LEFT - RIGHT)) *
        span;
    setAt(all.reduce((best, p) => (Math.abs(p.at - time) < Math.abs(best - time) ? p.at : best), all[0].at));
  };
  const nearest = (points) =>
    points.reduce((best, p) => (Math.abs(p.at - at) < Math.abs(best.at - at) ? p : best), points[0]);
  const count = Math.max(2, Math.min(6, Math.floor((width - LEFT) / 90)));
  return (
    <div className="chart" ref={ref} style={{ height }} onMouseMove={move} onMouseLeave={() => setAt(null)}>
      {width > 0 && (
        <svg width={width} height={height} role="img" aria-label={label}>
          <clipPath id={clip}>
            <rect x={LEFT - 6} y={TOP - 6} width={width - LEFT - RIGHT + 12} height={height - TOP - BOTTOM + 12} />
          </clipPath>
          {scale.map((t) => (
            <g key={t}>
              <line x1={LEFT} x2={width - RIGHT} y1={y(t)} y2={y(t)} className={t ? "grid" : "axis"} />
              <text x={LEFT - 8} y={y(t) + 4} textAnchor="end">
                {format(t)}
              </text>
            </g>
          ))}
          {Array.from({ length: count }, (_, i) => start + (span * i) / (count - 1)).map((t, i) => (
            <text key={t} x={x(t)} y={height - 8} textAnchor={i === 0 ? "start" : i === count - 1 ? "end" : "middle"}>
              {clock(t)}
            </text>
          ))}
          {mark && mark.at >= start && mark.at <= end && (
            <g>
              <line x1={x(mark.at)} x2={x(mark.at)} y1={TOP - 6} y2={height - BOTTOM} className="reference" />
              <text
                className="strong"
                x={x(mark.at) + (x(mark.at) > width / 2 ? -6 : 6)}
                y={TOP - 8}
                textAnchor={x(mark.at) > width / 2 ? "end" : "start"}
              >
                {mark.label}
              </text>
            </g>
          )}
          {at !== null && <line x1={x(at)} x2={x(at)} y1={TOP} y2={height - BOTTOM} className="axis" />}
          <g clipPath={`url(#${clip})`}>
            {series.map((s) => (
              <g key={s.name}>
                <polyline
                  points={s.points.map((p) => `${x(p.at)},${y(p.value)}`).join(" ")}
                  fill="none"
                  stroke={s.color}
                  strokeWidth="2"
                  strokeLinejoin="round"
                  strokeLinecap="round"
                />
                {(s.points.length < 25 ? s.points : [s.points.at(-1)]).map((p, i) => (
                  <circle
                    key={i}
                    cx={x(p.at)}
                    cy={y(p.value)}
                    r="4"
                    fill={s.color}
                    stroke="var(--card)"
                    strokeWidth="2"
                  />
                ))}
              </g>
            ))}
          </g>
        </svg>
      )}
      {at !== null && (
        <Tooltip
          x={x(at)}
          width={width}
          title={clock(at, true)}
          rows={series.map((s) => ({ name: s.name, color: s.color, value: format(nearest(s.points).value) }))}
        />
      )}
    </div>
  );
}

/** Ranked horizontal bars. */
export function Bars({ items, format = String, max, color = "var(--s1)" }) {
  const top = max || Math.max(...items.map((item) => item.value));
  return (
    <ul className="bars">
      {items.map((item, i) => (
        <li key={`${item.label}-${i}`} title={item.text || item.label}>
          <span className="bar-name">
            {item.label}
            {item.note && <small>{item.note}</small>}
          </span>
          <span className="bar-track">
            <i style={{ width: `${Math.max(1, (item.value / top) * 100)}%`, background: item.color || color }} />
          </span>
          <b>{format(item.value)}</b>
        </li>
      ))}
    </ul>
  );
}

/** One whole split into parts; the share is printed only where it fits. */
export function Split({ parts, format }) {
  const total = parts.reduce((sum, part) => sum + part.value, 0);
  return (
    <>
      <div className="split" role="img" aria-label={parts.map((p) => `${p.label}: ${format(p.value)}`).join(", ")}>
        {parts.map((part) => {
          const share = part.value / total;
          return (
            <span
              key={part.label}
              title={`${part.label}: ${format(part.value)}`}
              style={{ flexGrow: part.value, background: part.color }}
            >
              {share > 0.16 ? format(part.value) : ""}
            </span>
          );
        })}
      </div>
      <Legend items={parts.map((p) => ({ name: p.label, color: p.color }))} />
    </>
  );
}
