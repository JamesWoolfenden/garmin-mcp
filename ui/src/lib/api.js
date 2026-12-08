import { getIdToken } from "../firebase";

// Same-origin by default: Firebase Hosting rewrites /api/** to the Cloud Run
// service by name, so no backend URL is baked into the build.
const BASE = import.meta.env.VITE_API_URL || "/api";

async function req(path, opts = {}) {
  const token = await getIdToken();
  const res = await fetch(`${BASE}${path}`, {
    headers: {
      "Content-Type": "application/json",
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
      ...opts.headers,
    },
    ...opts,
  });
  if (res.status === 403) {
    // Unverified email is recoverable (verify, then retry): don't sign out.
    const body = await res.text().catch(() => "");
    if (body.includes("Email not verified")) throw new Error("EMAIL_NOT_VERIFIED");
    // Sign out and surface a clear message rather than leaving a broken state
    const { signOutUser } = await import("../firebase");
    await signOutUser();
    throw new Error("ACCESS_DENIED");
  }
  if (!res.ok) throw new Error(`${res.status} ${await res.text()}`);
  return res.json();
}

export const logFood      = (text) => req("/food", { method: "POST", body: JSON.stringify({ text }) });
export const logEntry     = (text) => req("/log",  { method: "POST", body: JSON.stringify({ text }) });
export const getTodayFood = ()     => req("/food/today");
export const deleteFood     = (id)       => req(`/food/${id}`, { method: "DELETE" });
export const logActivity    = (text) => req("/activity", { method: "POST", body: JSON.stringify({ text }) });
export const deleteActivity = (id)       => req(`/activity/${id}`, { method: "DELETE" });
export const getBalance   = (date) => req(date ? `/balance?date=${date}` : "/balance");
export const getProfile   = ()     => req("/profile");
export const updateProfile = (d)   => req("/profile", { method: "PUT", body: JSON.stringify(d) });

export async function subscribePush(subscription) {
  return req("/push/subscribe", { method: "POST", body: JSON.stringify(subscription) });
}
export async function unsubscribePush(endpoint) {
  return req("/push/unsubscribe", { method: "POST", body: JSON.stringify({ endpoint }) });
}
export const sendChat = (message, history = []) => req("/chat", {
  method: "POST",
  body: JSON.stringify({ message, history }),
});
export const getChatHistory = () => req("/chat/history");
export const createGarminUploadToken = () => req("/garmin/upload-token", { method: "POST" });
export const createMcpKey = () => req("/garmin/mcp-key", { method: "POST" });
export const requestAccess = () => req("/access-request", { method: "POST" });
export const getCyclingForecast = (rideType = "road", minHours = 2) =>
  req(`/cycling-forecast?ride_type=${encodeURIComponent(rideType)}&min_hours=${minHours}`);
export const getProgression = () => req("/progression");
export const getPowerCurve = (days = 90, indoor = "all") =>
  req(`/power-curve?days=${encodeURIComponent(days)}&indoor=${encodeURIComponent(indoor)}`);
export const getEvents = () => req("/events");
// extras (optional): { duration_days, distance_km, climbing_m } for a multi-day event
export const createEvent = (name, date, priority, extras) =>
  req("/events", { method: "POST", body: JSON.stringify({ name, date, priority, ...(extras || {}) }) });
export const deleteEvent = (id) => req(`/events/${encodeURIComponent(id)}`, { method: "DELETE" });
export const getTrainingPlan = () => req("/training-plan");
