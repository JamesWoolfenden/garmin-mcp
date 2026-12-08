import { shortDate } from "./chart";

export const PLAN_DEFAULT_WEEKS = 8;
export const PLAN_MAX_YEARS = 5;

export const PHASE_LABEL = { base: "Base", build: "Build", peak: "Peak", taper: "Taper" };

const STATUS = {
  on_track: { label: "On track", icon: "✓" },
  behind: { label: "Behind", icon: "▼" },
  ahead: { label: "Ahead", icon: "▲" },
};

// "2026-12-07" -> "7 Dec"
export const formatWeekStart = (iso) => shortDate(iso);

export function statusInfo(status) {
  return STATUS[status] || { label: "No data", icon: "–" };
}

export function phaseLabel(phase) {
  return PHASE_LABEL[phase] || (phase ? String(phase) : "");
}

// Consecutive weeks with the same phase -> [{phase, weeks:[...]}]
export function groupByPhase(weeks) {
  const groups = [];
  for (const w of weeks || []) {
    const last = groups[groups.length - 1];
    if (last && last.phase === w.phase) last.weeks.push(w);
    else groups.push({ phase: w.phase, weeks: [w] });
  }
  return groups;
}

const isoOf = (d) => {
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
};

export const todayIso = (now = new Date()) => isoOf(now);

export function maxEventDate(now = new Date()) {
  const d = new Date(now.getFullYear() + PLAN_MAX_YEARS, now.getMonth(), now.getDate());
  return isoOf(d);
}

// Index of the week containing `today` (week_start <= today < week_start + 7 days), else -1.
export function currentWeekIndex(weeks, today = todayIso()) {
  const list = weeks || [];
  for (let i = 0; i < list.length; i++) {
    const start = new Date(`${String(list[i].week_start).slice(0, 10)}T00:00:00`);
    if (Number.isNaN(start.getTime())) continue;
    const end = new Date(start);
    end.setDate(end.getDate() + 7);
    const t = new Date(`${today}T00:00:00`);
    if (t >= start && t < end) return i;
  }
  return -1;
}

export function isPastWeek(week, today = todayIso()) {
  const start = new Date(`${String(week.week_start).slice(0, 10)}T00:00:00`);
  if (Number.isNaN(start.getTime())) return false;
  start.setDate(start.getDate() + 7);
  return new Date(`${today}T00:00:00`) >= start;
}

// Bar width as a percentage (0-100) of the largest value.
export function barPercent(value, max) {
  if (!value || !max || max <= 0) return 0;
  return Math.max(0, Math.min(100, Math.round((value / max) * 100)));
}

export function maxHours(weeks) {
  return Math.max(0, ...(weeks || []).map((w) => w.target_hours || 0));
}

export function visibleWeeks(weeks, showAll, limit = PLAN_DEFAULT_WEEKS) {
  const list = weeks || [];
  return showAll ? list : list.slice(0, limit);
}

// A second A event is refused by the backend, so default to B once one exists.
export function defaultPriority(events) {
  return (events || []).some((e) => e.priority === "A") ? "B" : "A";
}

// "Tour: 13 days, about 108 km and 5.5 h a day"
export function tourLine(tour) {
  if (!tour || !(tour.days >= 2)) return "";
  const h = tour.daily_hours != null ? `${Number(Number(tour.daily_hours).toFixed(1))} h` : "";
  const km = tour.daily_km != null ? `${Math.round(tour.daily_km)} km` : "";
  const per = km && h ? `about ${km} and ${h} a day` : h ? `about ${h} a day` : km ? `about ${km} a day` : "";
  return `Tour: ${tour.days} days${per ? `, ${per}` : ""}`;
}

// "13 days" for a multi-day event, else ""
export function daysBadge(ev) {
  const n = Number(ev?.duration_days);
  return n >= 2 ? `${n} days` : "";
}

// Request options from the form's text fields; empty for a plain one-day event.
export function eventExtras({ days, distance, climbing }) {
  const out = {};
  const d = parseInt(days, 10);
  if (d >= 2) out.duration_days = d;
  if (String(distance ?? "").trim() !== "" && Number(distance) > 0) out.distance_km = Number(distance);
  if (String(climbing ?? "").trim() !== "" && Number(climbing) >= 0) out.climbing_m = Number(climbing);
  return out;
}

export function eventErrorMessage(err) {
  const msg = err?.message || "";
  if (msg.startsWith("409")) {
    const body = msg.replace(/^409\s*/, "");
    try {
      const j = JSON.parse(body);
      if (j && typeof j.detail === "string") return j.detail;
    } catch { /* plain text body */ }
    return body || "That event conflicts with an existing one.";
  }
  if (msg.startsWith("422")) return "Check the name and date";
  return msg || "Request failed.";
}
