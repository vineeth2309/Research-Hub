// Line chart on uPlot: several series over step (or epoch), optional smoothing and log y, cursor synced across charts.
// Points that are not a finite number (a loss gone NaN) are marked along the top of the plot.
import * as React from "react";
import uPlot from "uplot";
import "uplot/dist/uPlot.min.css";
import type { Series } from "@/lib/api";
import { fmt } from "@/lib/utils";

export interface ChartSeries { name: string; data: Series; color: string; dashed?: boolean }
type Points = [number, number][];

const ODD: Record<string, string> = { nan: "NaN", inf: "inf", "-inf": "−inf" };
/** A point's value as text: the number, or NaN / inf / −inf. */
export const pointText = (p: Series[number] | undefined) => (p && p[1] == null ? ODD[p[2] ?? "nan"] ?? "NaN" : fmt(p?.[1]));
const finite = (v: Series) => v.filter((d): d is [number, number] => d[1] != null);

function smooth(v: Points, a: number): Points {
  if (!a || v.length < 3) return v;
  let s = v[0][1];
  return v.map(([x, y], i) => { s = i ? a * s + (1 - a) * y : y; return [x, s]; });
}

export function Chart({ title, series, smoothing = 0, logy = false, syncKey = "hub", xLabel = "step", height = 150, headerRight }: {
  title: string; series: ChartSeries[]; smoothing?: number; logy?: boolean; syncKey?: string; xLabel?: string; height?: number; headerRight?: React.ReactNode;
}) {
  const ref = React.useRef<HTMLDivElement>(null);
  const plot = React.useRef<uPlot | null>(null);
  const [hover, setHover] = React.useState<{ x: number; vals: string[] } | null>(null);
  const prepared = React.useMemo(() => series.map((s) => ({
    ...s, data: smooth(finite(s.data).filter((d) => !logy || d[1] > 0), smoothing),
    odd: new Map(s.data.filter((d) => d[1] == null).map((d) => [d[0], ODD[d[2] ?? "nan"] ?? "NaN"])),
  })).filter((s) => s.data.length || s.odd.size), [series, smoothing, logy]);

  React.useEffect(() => {
    const el = ref.current;
    if (!el || !prepared.length) return;
    const xs = Array.from(new Set(prepared.flatMap((s) => [...s.data.map((d) => d[0]), ...s.odd.keys()]))).sort((a, b) => a - b);
    const idx = new Map(xs.map((x, i) => [x, i]));
    const data: (number | null)[][] = [xs, ...prepared.map((s) => { const col = new Array(xs.length).fill(null); s.data.forEach(([x, y]) => { col[idx.get(x)!] = y; }); return col; })];
    const css = (n: string) => getComputedStyle(document.documentElement).getPropertyValue(n).trim();
    const muted = `hsl(${css("--muted-foreground")})`, grid = `hsl(${css("--border")})`, danger = `hsl(${css("--danger")})`;
    const opts: uPlot.Options = {
      width: el.clientWidth, height, cursor: { sync: { key: syncKey }, points: { size: 7 }, drag: { x: false, y: false } },
      legend: { show: false }, padding: [6, 8, 0, 0],
      scales: { x: { time: false }, y: { distr: logy ? 3 : 1 } },
      axes: [
        { stroke: muted, grid: { show: false }, ticks: { stroke: grid }, font: "10px JetBrains Mono", size: 22, values: (_u, vals) => vals.map((v) => (v >= 1000 ? `${(v / 1000).toFixed(v % 1000 ? 1 : 0)}k` : String(v))) },
        { stroke: muted, grid: { stroke: grid, width: 1 }, ticks: { show: false }, font: "10px JetBrains Mono", size: 58, values: (_u, vals) => { const step = vals.length > 1 ? Math.abs(vals[1] - vals[0]) : Math.abs(vals[0]) || 1; const dp = Math.max(0, Math.min(6, Math.ceil(-Math.log10(step || 1)))); return vals.map((v) => (Math.abs(v) >= 1000 ? fmt(v) : v.toFixed(dp))); } },
      ],
      series: [{}, ...prepared.map((s) => ({ stroke: s.color, width: s.dashed ? 1.2 : 1.8, dash: s.dashed ? [4, 3] : undefined, spanGaps: true, points: { show: false } }))],
      hooks: {
        setCursor: [(u) => { const i = u.cursor.idx; if (i == null) { setHover(null); return; } const x = u.data[0][i] as number; setHover({ x, vals: prepared.map((s, k) => s.odd.get(x) ?? fmt(u.data[k + 1][i] as number | null)) }); }],
        draw: [(u) => { // a short red tick along the top for every point that is not a finite number
          const { ctx, bbox } = u, w = Math.max(2, devicePixelRatio * 1.5);
          ctx.save(); ctx.fillStyle = danger;
          prepared.forEach((s) => s.odd.forEach((_l, x) => ctx.fillRect(u.valToPos(x, "x", true) - w / 2, bbox.top, w, 7 * devicePixelRatio)));
          ctx.restore();
        }],
      },
    };
    plot.current = new uPlot(opts, data as uPlot.AlignedData, el);
    const ro = new ResizeObserver(() => plot.current?.setSize({ width: el.clientWidth, height }));
    ro.observe(el);
    return () => { ro.disconnect(); plot.current?.destroy(); plot.current = null; };
  }, [prepared, logy, syncKey, height]);

  if (!prepared.length) return null;
  const raw = series.find((s) => s.name === prepared[0].name)?.data ?? [];
  const odd = prepared[0].odd, firstOdd = odd.size ? Math.min(...odd.keys()) : null;
  return (
    <figure className="card min-w-0 px-3 pb-2 pt-2.5">
      <figcaption className="flex items-center justify-between gap-2">
        <span className="truncate font-mono text-[12px] font-medium" title={title}>{title}</span>
        <span className="flex shrink-0 items-center gap-2 font-mono text-[11.5px] text-muted-foreground">
          {firstOdd != null && !hover && <span className="text-danger" title={`${odd.size.toLocaleString()} point${odd.size === 1 ? " is" : "s are"} not a finite number, the first at ${xLabel} ${firstOdd.toLocaleString()}`}>{odd.get(firstOdd)} at {firstOdd.toLocaleString()}</span>}
          {hover ? <span>{xLabel} {hover.x.toLocaleString()} · {hover.vals.map((v, i) => <span key={i} style={{ color: prepared[i].color }}>{v}{i < hover.vals.length - 1 ? " " : ""}</span>)}</span> : !(firstOdd != null && raw[raw.length - 1]?.[1] == null) && <span>{pointText(raw[raw.length - 1])}</span>}
          {headerRight}
        </span>
      </figcaption>
      <div ref={ref} className="mt-1" />
      {prepared.length > 1 && (
        <div className="mt-1 flex flex-wrap gap-x-3 gap-y-0.5 text-[11px] text-muted-foreground">
          {prepared.map((s) => <span key={s.name} className="inline-flex items-center gap-1.5"><span className="h-2 w-2 rounded-sm" style={{ background: s.color }} />{s.name}</span>)}
        </div>
      )}
    </figure>
  );
}

export function Sparkline({ data: all, color = "hsl(var(--primary))", height = 36 }: { data: Series; color?: string; height?: number }) {
  const data = finite(all);
  if (data.length < 2) return <div style={{ height }} />;
  const xs = data.map((d) => d[0]), ys = data.map((d) => d[1]);
  const x0 = Math.min(...xs), x1 = Math.max(...xs) || 1, lo = Math.min(...ys), hi = Math.max(...ys);
  const pts = data.map((d) => `${(300 * (d[0] - x0) / (x1 - x0 || 1)).toFixed(1)},${(height - 4 - (height - 8) * ((d[1] - lo) / (hi - lo || 1))).toFixed(1)}`).join(" ");
  return <svg viewBox={`0 0 300 ${height}`} preserveAspectRatio="none" className="w-full" style={{ height }} aria-hidden="true"><polyline points={pts} fill="none" stroke={color} strokeWidth="2" vectorEffect="non-scaling-stroke" /></svg>;
}
