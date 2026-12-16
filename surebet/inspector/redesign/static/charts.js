// Malé SVG grafy bez závislostí. Všetky vracajú prvok pripravený na vloženie; farby cez CSS premenné/hex.
import { h, svgEl, isNum } from "./core.js";

const niceStep = (span, n) => {
  const raw = span / Math.max(1, n), p = 10 ** Math.floor(Math.log10(raw || 1)), m = raw / p;
  return (m <= 1 ? 1 : m <= 2 ? 2 : m <= 5 ? 5 : 10) * p;
};
function niceRange(lo, hi, ticks = 4) {
  if (lo === hi) { lo -= 1; hi += 1; }
  const step = niceStep(hi - lo, ticks);
  const a = Math.floor(lo / step) * step, b = Math.ceil(hi / step) * step;
  const out = []; for (let v = a; v <= b + step / 2; v += step) out.push(+v.toFixed(10));
  return { lo: a, hi: b, ticks: out };
}

function frame(width, height, label) {
  const svg = svgEl("svg", { viewBox: `0 0 ${width} ${height}`, class: "chart", role: "img", preserveAspectRatio: "none" });
  if (label) svg.setAttribute("aria-label", label);
  return svg;
}

function tooltip(wrap) {
  const tip = h("div", { class: "chart-tip", hidden: true });
  wrap.append(tip);
  return {
    show(html, x, y) { tip.hidden = false; tip.replaceChildren(...html); const w = wrap.clientWidth; tip.style.left = `${Math.min(Math.max(x, 60), w - 60)}px`; tip.style.top = `${y}px`; },
    hide() { tip.hidden = true; },
  };
}

/**
 * Čiarový/plošný graf. series: [{name, color, points:[[x, y]], area?}] (x = číslo, napr. časová pečiatka).
 * opts: {height, xFmt(x), yFmt(y), yMin, yMax, zero (vždy ukáž nulu), xTicks}
 */
export function lineChart(series, { width = 800, height = 220, xFmt = String, yFmt = String, yMin, yMax, zero = false, xTicks = 5, label = "" } = {}) {
  const W = width, H = height, m = { l: 52, r: 12, t: 10, b: 24 };
  const pts = series.flatMap((s) => s.points.filter(([, y]) => isNum(y)));
  const wrap = h("div", { class: "chart-wrap", style: { height: `${height}px` } });
  if (!pts.length) { wrap.append(h("div", { class: "chart-empty" }, "Zatiaľ bez dát")); return wrap; }
  let ylo = yMin ?? Math.min(...pts.map((p) => p[1])), yhi = yMax ?? Math.max(...pts.map((p) => p[1]));
  if (zero) { ylo = Math.min(ylo, 0); yhi = Math.max(yhi, 0); if (ylo === yhi) yhi = 1; }
  const yr = yMin != null && yMax != null ? { lo: yMin, hi: yMax, ticks: niceRange(yMin, yMax).ticks } : niceRange(ylo, yhi);
  const xs = pts.map((p) => p[0]), xlo = Math.min(...xs), xhi = Math.max(...xs);
  const X = (x) => m.l + (xhi === xlo ? 0.5 : (x - xlo) / (xhi - xlo)) * (W - m.l - m.r);
  const Y = (y) => H - m.b - ((y - yr.lo) / (yr.hi - yr.lo || 1)) * (H - m.t - m.b);
  const svg = frame(W, H, label);
  for (const t of yr.ticks) {
    svg.append(svgEl("line", { x1: m.l, x2: W - m.r, y1: Y(t), y2: Y(t), class: t === 0 ? "ch-zero" : "ch-grid" }));
    const tx = svgEl("text", { x: m.l - 8, y: Y(t) + 4, class: "ch-tick", "text-anchor": "end" }); tx.textContent = yFmt(t); svg.append(tx);
  }
  for (let i = 0; i < xTicks; i++) {
    const x = xlo + ((xhi - xlo) * i) / Math.max(1, xTicks - 1);
    const tx = svgEl("text", { x: X(x), y: H - 6, class: "ch-tick", "text-anchor": i === 0 ? "start" : i === xTicks - 1 ? "end" : "middle" });
    tx.textContent = xFmt(x); svg.append(tx);
  }
  for (const s of series) {
    const p = s.points.filter(([, y]) => isNum(y));
    if (!p.length) continue;
    let prev = null;
    const d = s.points.map(([x, y]) => {
      if (!isNum(y)) { prev = null; return ""; }
      const move = prev == null || x - prev > s.gapLimit;
      prev = x;
      const pt = `${X(x).toFixed(1)} ${Y(y).toFixed(1)}`;
      return move ? `M${pt}L${pt}` : `L${pt}`;
    }).join(" ");
    if (s.area) svg.append(svgEl("path", { d: `${d} L${X(p.at(-1)[0]).toFixed(1)} ${Y(Math.max(yr.lo, 0)).toFixed(1)} L${X(p[0][0]).toFixed(1)} ${Y(Math.max(yr.lo, 0)).toFixed(1)}Z`, fill: s.color, opacity: ".14" }));
    svg.append(svgEl("path", { d, fill: "none", stroke: s.color, "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round", "vector-effect": "non-scaling-stroke" }));
  }
  const cursor = svgEl("line", { y1: m.t, y2: H - m.b, class: "ch-cursor", visibility: "hidden" });
  svg.append(cursor);
  wrap.append(svg);
  const tip = tooltip(wrap);
  svg.addEventListener("mousemove", (e) => {
    const r = svg.getBoundingClientRect(), gx = ((e.clientX - r.left) / r.width) * W;
    let best = null;
    for (const s of series) for (const p of s.points) if (isNum(p[1]) && (!best || Math.abs(X(p[0]) - gx) < Math.abs(X(best.p[0]) - gx))) best = { p };
    if (!best) return;
    cursor.setAttribute("x1", X(best.p[0])); cursor.setAttribute("x2", X(best.p[0])); cursor.setAttribute("visibility", "visible");
    const rows = series.map((s) => { const q = s.points.find((p) => p[0] === best.p[0]); return q && isNum(q[1]) ? `${s.name ? `${s.name}: ` : ""}${yFmt(q[1])}` : null; }).filter(Boolean);
    tip.show([h("b", xFmt(best.p[0])), ...rows.map((t) => h("div", t))], (X(best.p[0]) / W) * r.width, 6);
  });
  svg.addEventListener("mouseleave", () => { cursor.setAttribute("visibility", "hidden"); tip.hide(); });
  return wrap;
}

/** Stĺpcový graf so zápornými hodnotami. bars: [{label, value, color?}]. */
export function barChart(bars, { width = 800, height = 200, yFmt = String, posColor = "var(--success)", negColor = "var(--error)", label = "" } = {}) {
  const W = width, H = height, m = { l: 52, r: 8, t: 10, b: 26 };
  const wrap = h("div", { class: "chart-wrap", style: { height: `${height}px` } });
  const vals = bars.map((b) => b.value).filter(isNum);
  if (!bars.length) { wrap.append(h("div", { class: "chart-empty" }, "Zatiaľ bez dát")); return wrap; }
  const yr = niceRange(Math.min(0, ...vals), Math.max(0, ...vals), 3);
  const Y = (y) => H - m.b - ((y - yr.lo) / (yr.hi - yr.lo || 1)) * (H - m.t - m.b);
  const svg = frame(W, H, label);
  for (const t of yr.ticks) {
    svg.append(svgEl("line", { x1: m.l, x2: W - m.r, y1: Y(t), y2: Y(t), class: t === 0 ? "ch-zero" : "ch-grid" }));
    const tx = svgEl("text", { x: m.l - 8, y: Y(t) + 4, class: "ch-tick", "text-anchor": "end" }); tx.textContent = yFmt(t); svg.append(tx);
  }
  const bw = (W - m.l - m.r) / bars.length;
  const tip = tooltip(wrap);
  bars.forEach((b, i) => {
    const x = m.l + i * bw + bw * 0.18, w = bw * 0.64, v = isNum(b.value) ? b.value : 0;
    const y0 = Y(0), y1 = Y(v);
    const r = svgEl("rect", { x, y: Math.min(y0, y1), width: w, height: Math.max(1.5, Math.abs(y1 - y0)), rx: 3, fill: b.color || (v >= 0 ? posColor : negColor) });
    r.addEventListener("mousemove", () => tip.show([h("b", b.label), h("div", yFmt(v))], ((x + w / 2) / W) * wrap.clientWidth, 6));
    r.addEventListener("mouseleave", () => tip.hide());
    svg.append(r);
    const tx = svgEl("text", { x: x + w / 2, y: H - 8, class: "ch-tick", "text-anchor": "middle" }); tx.textContent = b.label; svg.append(tx);
  });
  wrap.append(svg);
  return wrap;
}

/** Sparkline pre karty. values: [číslo|null]. */
export function sparkline(values, { width = 120, height = 32, color = "var(--accent)" } = {}) {
  const v = values.filter(isNum);
  const svg = svgEl("svg", { viewBox: `0 0 ${width} ${height}`, width, height, class: "spark" });
  if (v.length < 2) return svg;
  const lo = Math.min(...v), hi = Math.max(...v), span = hi - lo || 1;
  const d = values.map((y, i) => (isNum(y) ? `${i ? "L" : "M"}${((i / (values.length - 1)) * width).toFixed(1)} ${(height - 3 - ((y - lo) / span) * (height - 6)).toFixed(1)}` : "")).join(" ");
  svg.append(svgEl("path", { d, fill: "none", stroke: color, "stroke-width": 1.75, "stroke-linecap": "round", "stroke-linejoin": "round" }));
  return svg;
}

/** Prstencový graf. parts: [{label, value, color}]. */
export function donut(parts, { size = 140, thickness = 18, center } = {}) {
  const total = parts.reduce((a, p) => a + Math.max(0, p.value || 0), 0);
  const svg = svgEl("svg", { viewBox: `0 0 ${size} ${size}`, width: size, height: size, class: "donut" });
  const r = (size - thickness) / 2, c = size / 2, circ = 2 * Math.PI * r;
  svg.append(svgEl("circle", { cx: c, cy: c, r, fill: "none", stroke: "var(--surface-3)", "stroke-width": thickness }));
  let off = 0;
  if (total > 0) for (const p of parts) {
    const len = (Math.max(0, p.value || 0) / total) * circ;
    svg.append(svgEl("circle", { cx: c, cy: c, r, fill: "none", stroke: p.color, "stroke-width": thickness, "stroke-dasharray": `${len} ${circ - len}`, "stroke-dashoffset": -off, transform: `rotate(-90 ${c} ${c})` }));
    off += len;
  }
  if (center != null) { const t = svgEl("text", { x: c, y: c + 5, "text-anchor": "middle", class: "donut-c" }); t.textContent = center; svg.append(t); }
  return svg;
}
