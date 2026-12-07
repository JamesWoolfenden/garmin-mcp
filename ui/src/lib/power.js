// Power-curve helpers for the Ride tab (pure, so they're easy to test).

export const POWER_DURATIONS = [
  { key: "5s", label: "5 s" },
  { key: "1min", label: "1 min" },
  { key: "5min", label: "5 min" },
  { key: "20min", label: "20 min" },
  { key: "60min", label: "60 min" },
];
export const POWER_INDOOR = [
  { id: "all", label: "All" },
  { id: "indoor", label: "Indoor" },
  { id: "outdoor", label: "Outdoor" },
];
export const POWER_PERIODS = [30, 90, 365];

// Automatic follow-up calls per load (an uncached request only analyses a
// bounded number of rides, so the UI keeps asking until complete).
export const MAX_POWER_CALLS = 20;
// Wait before retrying a 429 (another request holds the decode slot).
export const POWER_RETRY_MS = 4000;
export const MAX_POWER_429_RETRIES = 3;

const KEY = "fuel.powerPrefs";
const DEFAULTS = { days: 90, indoor: "all" };

export function loadPowerPrefs() {
  try {
    const p = JSON.parse(localStorage.getItem(KEY) || "{}");
    return {
      days: POWER_PERIODS.includes(p.days) ? p.days : DEFAULTS.days,
      indoor: POWER_INDOOR.some((o) => o.id === p.indoor) ? p.indoor : DEFAULTS.indoor,
    };
  } catch {
    return { ...DEFAULTS };
  }
}

export function savePowerPrefs(prefs) {
  try {
    localStorage.setItem(KEY, JSON.stringify(prefs));
  } catch {
    /* storage blocked: the choice just won't persist */
  }
}

// Bar width (0-100) relative to the largest best-effort in the table.
export function barPercent(watts, maxWatts) {
  if (!watts || !maxWatts) return 0;
  return Math.max(0, Math.min(100, (watts / maxWatts) * 100));
}

// "+20 W (+10.5%)" / "−5 W (−2.0%)" / "no change"; null when no comparison.
export function formatChange(change) {
  if (!change) return null;
  const w = Math.round(change.watts);
  if (w === 0) return { dir: "flat", text: "no change" };
  const sign = w > 0 ? "+" : "−";
  const pct = change.pct != null ? ` (${sign}${Math.abs(change.pct).toFixed(1)}%)` : "";
  return { dir: w > 0 ? "up" : "down", text: `${sign}${Math.abs(w)} W${pct}` };
}

// The note that explains why loading paused. The backend's `notes` start with the
// gap-policy explanation, so picking notes[0] showed the wrong sentence.
export function limitNote(data) {
  const notes = data?.notes || [];
  const hit = notes.find((n) => /limit|throttl|rate|too many|wait|later/i.test(n));
  return hit || "Garmin is limiting requests.";
}
