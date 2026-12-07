// Axis helpers for the progress charts.

// Round tick values (e.g. 62, 63, 64) that cover [min, max]. A flat series gets a
// small band around it so the line sits mid-chart instead of on an edge.
export function niceTicks(min, max, count = 4) {
  if (min === max) {
    const d = Math.abs(min) * 0.03 || 1;
    min -= d;
    max += d;
  }
  const rough = (max - min) / Math.max(1, count - 1);
  const mag = Math.pow(10, Math.floor(Math.log10(rough)));
  const norm = rough / mag;
  const step = (norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 5 ? 5 : 10) * mag;
  const lo = Math.floor(min / step + 1e-9) * step;
  const hi = Math.ceil(max / step - 1e-9) * step;
  const ticks = [];
  for (let v = lo; v <= hi + step / 2; v += step) ticks.push(Number(v.toFixed(6)));
  const decimals = Math.max(0, -Math.floor(Math.log10(step) + 1e-9));
  return { ticks, lo: ticks[0], hi: ticks[ticks.length - 1], step, decimals };
}

// "2026-10-29" -> "29 Oct". Returns "" for anything unparseable.
export function shortDate(iso) {
  const d = new Date(`${String(iso).slice(0, 10)}T00:00:00`);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleDateString("en-GB", { day: "numeric", month: "short" });
}
