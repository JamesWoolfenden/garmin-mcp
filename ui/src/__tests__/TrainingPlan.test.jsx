import { render, screen, waitFor, within, act, fireEvent } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";

vi.mock("../firebase", () => ({
  auth: {},
  signInWithGoogle: vi.fn(),
  signInWithEmail: vi.fn(),
  registerWithEmail: vi.fn(),
  signOutUser: vi.fn(),
  getIdToken: vi.fn().mockResolvedValue("test-token"),
}));

vi.mock("../lib/api", () => ({
  getCyclingForecast: vi.fn(),
  getProgression: vi.fn(),
  getPowerCurve: vi.fn().mockResolvedValue({ current: {}, complete: true }),
  getEvents: vi.fn(),
  createEvent: vi.fn(),
  deleteEvent: vi.fn(),
  getTrainingPlan: vi.fn(),
  createGarminUploadToken: vi.fn(),
  createMcpKey: vi.fn(),
}));

import { CyclingProgress } from "../App.jsx";
import { TrainingPlan } from "../TrainingPlan.jsx";
import { getEvents, createEvent, deleteEvent, getTrainingPlan, getCyclingForecast, getProgression } from "../lib/api";
import {
  groupByPhase, currentWeekIndex, isPastWeek, barPercent, maxHours, visibleWeeks,
  statusInfo, defaultPriority, formatWeekStart, eventErrorMessage, maxEventDate, todayIso,
  tourLine, daysBadge, eventExtras,
} from "../lib/plan";

const PHASES = ["base", "base", "build", "build", "build", "build", "build", "build", "peak", "peak", "taper"];
const makeWeeks = (n = PHASES.length) => Array.from({ length: n }, (_, i) => {
  const d = new Date(2026, 11, 7 + 7 * i); // 7 Dec 2026 is a Monday
  const p = (x) => String(x).padStart(2, "0");
  return {
    week_start: `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`,
    weeks_to_event: n - i,
    phase: PHASES[i % PHASES.length],
    recovery: i === 3,
    target_hours: 4 + i * 0.5,
    target_load: 180 + i * 10,
    long_ride_hours: 1.5 + i * 0.1,
    back_to_back: i === 5 ? { days: 2, hours_per_day: 3.2 } : null,
    events: i === 2 ? ["Local sportive"] : [],
    note: "",
  };
});

const plan = (over = {}) => ({
  status: "ok",
  event_source: "events",
  message: "20 weeks to London to Barcelona: build gradually.",
  event: { name: "London to Barcelona", date: "2027-05-02", priority: "A" },
  baseline: { source: "actual", hours_per_week: 4.6, load_per_week: 179, load_per_hour: 39, notes: ["Baseline from your last 6 weeks."] },
  weeks: makeWeeks(),
  back_to_back_weeks: [],
  events_in_plan: ["Local sportive"],
  summary: { phase_weeks: { base: 2, build: 6, peak: 2, taper: 1 }, peak_week_hours: 9.2, peak_vs_baseline: 2.0 },
  progress: {
    form_tsb: -3.3, adjust: false, adjust_reasons: [], adjust_actions: [],
    current_week: { target_load: 180, actual_load_so_far: 40, load_remaining: 140, days_left: 6, status: "on_track" },
    recent_weeks: [
      { week_start: "2026-11-23", target_load: 170, actual_load: 150, ratio: 0.88, status: "behind" },
      { week_start: "2026-11-30", target_load: 175, actual_load: 200, ratio: 1.14, status: "ahead" },
    ],
    outdoor_climbing_m_last_weeks: 2723,
  },
  notes: ["Training load is estimated."],
  assumptions: ["Generic progression, not coaching."],
  ...over,
});

const eventsResp = (over = {}) => ({
  events: [
    { id: "e1", name: "London to Barcelona", date: "2027-05-02", priority: "A", created_at: "2026-12-01" },
    { id: "e2", name: "Local sportive", date: "2027-01-24", priority: "B", created_at: "2026-12-01" },
  ],
  profile_goal_fallback: null,
  ...over,
});

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  getEvents.mockReset();
  createEvent.mockReset();
  deleteEvent.mockReset();
  getTrainingPlan.mockReset();
  getEvents.mockResolvedValue(eventsResp());
  getTrainingPlan.mockResolvedValue(plan());
  vi.useFakeTimers({ toFake: ["Date"], now: new Date(2026, 11, 8, 10, 0, 0) }); // Tue 8 Dec 2026
});
afterEach(() => vi.useRealTimers());

describe("plan helpers", () => {
  it("formats the week start", () => {
    expect(formatWeekStart("2026-12-07")).toBe("7 Dec");
  });
  it("groups consecutive weeks by phase", () => {
    const g = groupByPhase(makeWeeks());
    expect(g.map((x) => [x.phase, x.weeks.length])).toEqual([["base", 2], ["build", 6], ["peak", 2], ["taper", 1]]);
    expect(groupByPhase([])).toEqual([]);
  });
  it("picks the current week and past weeks by date", () => {
    const w = makeWeeks();
    expect(currentWeekIndex(w, "2026-12-08")).toBe(0);
    expect(currentWeekIndex(w, "2026-12-13")).toBe(0);
    expect(currentWeekIndex(w, "2026-12-15")).toBe(1);
    expect(currentWeekIndex(w, "2026-11-01")).toBe(-1);
    expect(currentWeekIndex([], "2026-12-08")).toBe(-1);
    expect(isPastWeek(w[0], "2026-12-15")).toBe(true);
    expect(isPastWeek(w[1], "2026-12-15")).toBe(false);
  });
  it("scales bars", () => {
    expect(barPercent(5, 10)).toBe(50);
    expect(barPercent(null, 10)).toBe(0);
    expect(barPercent(20, 10)).toBe(100);
    expect(barPercent(5, 0)).toBe(0);
    expect(maxHours(makeWeeks(3))).toBe(5);
  });
  it("limits visible weeks", () => {
    expect(visibleWeeks(makeWeeks(), false)).toHaveLength(8);
    expect(visibleWeeks(makeWeeks(), true)).toHaveLength(11);
  });
  it("labels statuses", () => {
    expect(statusInfo("on_track").label).toBe("On track");
    expect(statusInfo("behind").label).toBe("Behind");
    expect(statusInfo("ahead").label).toBe("Ahead");
    expect(statusInfo("zzz").label).toBe("No data");
  });
  it("defaults priority to B once an A event exists", () => {
    expect(defaultPriority([])).toBe("A");
    expect(defaultPriority([{ priority: "B" }])).toBe("A");
    expect(defaultPriority([{ priority: "A" }])).toBe("B");
  });
  it("maps event errors", () => {
    expect(eventErrorMessage(new Error('409 {"detail":"Only one A event is allowed."}'))).toBe("Only one A event is allowed.");
    expect(eventErrorMessage(new Error("409 Limit of 10 events reached"))).toBe("Limit of 10 events reached");
    expect(eventErrorMessage(new Error("422 {...}"))).toBe("Check the name and date");
  });
  it("computes the date bounds", () => {
    expect(todayIso(new Date(2026, 11, 8))).toBe("2026-12-08");
    expect(maxEventDate(new Date(2026, 11, 8))).toBe("2031-12-08");
  });
});

describe("TrainingPlan summary", () => {
  it("shows the message, event, weeks to go and no fallback note", async () => {
    render(<TrainingPlan />);
    expect(await screen.findByText(/20 weeks to London to Barcelona: build gradually/)).toBeInTheDocument();
    expect(screen.getByTestId("plan-event")).toHaveTextContent("London to Barcelona");
    expect(screen.getByTestId("plan-event")).toHaveTextContent("2 May");
    expect(screen.getByTestId("plan-event")).toHaveTextContent("11 weeks to go");
    expect(screen.queryByText(/Using the goal from your settings/)).toBeNull();
  });

  it("shows the profile-goal note when the goal is the fallback", async () => {
    getTrainingPlan.mockResolvedValue(plan({ event_source: "profile_goal" }));
    getEvents.mockResolvedValue(eventsResp({
      events: [],
      profile_goal_fallback: { name: "London to Barcelona", date: "2027-05-02", priority: "A", source: "profile_goal" },
    }));
    render(<TrainingPlan />);
    expect(await screen.findByText(/Using the goal from your settings; add an A event below to replace it/)).toBeInTheDocument();
    expect(screen.getByText(/from your settings/i, { selector: "[data-testid='fallback-goal'] *" })).toBeInTheDocument();
  });

  it("copies the settings goal into the form as an A event", async () => {
    getEvents.mockResolvedValue(eventsResp({
      events: [],
      profile_goal_fallback: { name: "London to Barcelona", date: "2027-05-02", priority: "A", source: "profile_goal" },
    }));
    render(<TrainingPlan />);
    fireEvent.click(await screen.findByRole("button", { name: "Use as an A event" }));
    expect(screen.getByLabelText("Event name")).toHaveValue("London to Barcelona");
    expect(screen.getByLabelText("Event date")).toHaveValue("2027-05-02");
    expect(screen.getByLabelText("Priority")).toHaveValue("A");
    fireEvent.change(screen.getByLabelText("Days"), { target: { value: "13" } });
    fireEvent.click(screen.getByRole("button", { name: "Add event" }));
    await waitFor(() => expect(createEvent).toHaveBeenCalledWith(
      "London to Barcelona", "2027-05-02", "A", expect.objectContaining({ duration_days: 13 }),
    ));
  });
});

describe("adjust banner", () => {
  it("is hidden when no adjustment is needed", async () => {
    render(<TrainingPlan />);
    await screen.findByText(/build gradually/);
    expect(screen.queryByText(/Suggested adjustment/)).toBeNull();
  });

  it("lists reasons and actions with a text label", async () => {
    const p = plan();
    p.progress.adjust = true;
    p.progress.adjust_reasons = ["You are carrying fatigue (form -22)."];
    p.progress.adjust_actions = ["Swap Thursday's long ride for an easy spin."];
    getTrainingPlan.mockResolvedValue(p);
    render(<TrainingPlan />);
    const banner = await screen.findByTestId("plan-adjust");
    expect(within(banner).getByText(/Suggested adjustment/)).toBeInTheDocument();
    expect(within(banner).getByText(/carrying fatigue/)).toBeInTheDocument();
    expect(within(banner).getByText(/easy spin/)).toBeInTheDocument();
  });
});

describe("this week card", () => {
  it.each([
    ["on_track", "On track"],
    ["behind", "Behind"],
    ["ahead", "Ahead"],
  ])("shows %s as a text chip", async (status, label) => {
    const p = plan();
    p.progress.current_week.status = status;
    getTrainingPlan.mockResolvedValue(p);
    render(<TrainingPlan />);
    const card = await screen.findByTestId("plan-this-week");
    expect(within(card).getByText(new RegExp(label))).toBeInTheDocument();
    expect(within(card).getByText("Base")).toBeInTheDocument();
    expect(within(card).getByText(/4\.0 h/)).toBeInTheDocument();
    expect(within(card).getByText(/target load 180/i)).toBeInTheDocument();
    expect(within(card).getByText(/40 so far/)).toBeInTheDocument();
    expect(within(card).getByText(/140 remaining/)).toBeInTheDocument();
    expect(within(card).getByText(/6 days left/)).toBeInTheDocument();
  });
});

describe("weeks table", () => {
  it("shows 8 rows by default and expands with Show all", async () => {
    render(<TrainingPlan />);
    const table = await screen.findByRole("table", { name: /Planned weeks/i });
    expect(within(table).getAllByTestId("plan-week-row")).toHaveLength(8);
    await userEvent.click(screen.getByRole("button", { name: "Show all 11 weeks" }));
    expect(within(table).getAllByTestId("plan-week-row")).toHaveLength(11);
    expect(screen.getByRole("button", { name: /Show first 8 weeks/ })).toBeInTheDocument();
  });

  it("renders week details, markers and phase headers", async () => {
    render(<TrainingPlan />);
    const table = await screen.findByRole("table", { name: /Planned weeks/i });
    const rows = within(table).getAllByTestId("plan-week-row");
    expect(within(rows[0]).getByText("7 Dec")).toBeInTheDocument();
    expect(rows[0]).toHaveAttribute("aria-current", "date");
    expect(within(rows[2]).getByText("Local sportive")).toBeInTheDocument();
    expect(within(rows[3]).getByText("recovery")).toBeInTheDocument();
    expect(within(rows[5]).getByText(/back-to-back 2×3\.2 h/)).toBeInTheDocument();
    expect(within(table).getAllByTestId("plan-phase-row").length).toBe(2);
    expect(within(table).getByText(/Base · 2 weeks/)).toBeInTheDocument();
  });

  it("dims past weeks", async () => {
    vi.setSystemTime(new Date(2026, 11, 16, 10, 0, 0)); // week 2 is current
    render(<TrainingPlan />);
    const table = await screen.findByRole("table", { name: /Planned weeks/i });
    const rows = within(table).getAllByTestId("plan-week-row");
    expect(rows[0].className).toMatch(/plan-past/);
    expect(rows[1]).toHaveAttribute("aria-current", "date");
  });
});

describe("recent weeks and notes", () => {
  it("shows planned vs actual with status chips and the climbing note", async () => {
    render(<TrainingPlan />);
    const recent = await screen.findByRole("table", { name: /Recent weeks/i });
    const rows = within(recent).getAllByTestId("plan-recent-row");
    expect(rows).toHaveLength(2);
    expect(within(rows[0]).getByText("23 Nov")).toBeInTheDocument();
    expect(within(rows[0]).getByText(/Behind/)).toBeInTheDocument();
    expect(within(rows[1]).getByText(/Ahead/)).toBeInTheDocument();
    expect(screen.getByText(/Outdoor climbing, last weeks: 2723 m\. Zwift climbing is not counted\./)).toBeInTheDocument();
  });

  it("has an About this plan disclosure that says it is not coaching", async () => {
    render(<TrainingPlan />);
    const about = (await screen.findByText(/About this plan/)).closest("details");
    expect(within(about).getByText(/generic advice, not coaching/i)).toBeInTheDocument();
    expect(within(about).getByText(/Generic progression, not coaching/)).toBeInTheDocument();
    expect(within(about).getByText(/Baseline from your last 6 weeks/)).toBeInTheDocument();
    expect(within(about).getByText(/Training load is estimated/)).toBeInTheDocument();
  });
});

describe("no event / event passed", () => {
  it.each([
    ["no_event", "Add an A event to get a plan."],
    ["event_passed", "Your event has passed; add a new one."],
  ])("shows the %s message and keeps the form usable", async (status, message) => {
    getTrainingPlan.mockResolvedValue(plan({ status, message, weeks: [], event: null, progress: null, summary: null }));
    getEvents.mockResolvedValue(eventsResp({ events: [] }));
    render(<TrainingPlan />);
    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(screen.queryByRole("table", { name: /Planned weeks/i })).toBeNull();
    expect(screen.getByLabelText("Event name")).toBeEnabled();
    expect(screen.getByRole("button", { name: "Add event" })).toBeInTheDocument();
  });
});

describe("events editor", () => {
  it("lists events with priority badges and defaults the priority to B when an A exists", async () => {
    render(<TrainingPlan />);
    const list = await screen.findByRole("list", { name: /Target events/i });
    expect(within(list).getByText("London to Barcelona")).toBeInTheDocument();
    expect(within(list).getByText("A")).toBeInTheDocument();
    expect(within(list).getByText("B")).toBeInTheDocument();
    expect(screen.getByLabelText("Priority")).toHaveValue("B");
  });

  it("limits the form inputs", async () => {
    render(<TrainingPlan />);
    const name = await screen.findByLabelText("Event name");
    expect(name).toHaveAttribute("maxlength", "120");
    const date = screen.getByLabelText("Event date");
    expect(date).toHaveAttribute("min", "2026-12-08");
    expect(date).toHaveAttribute("max", "2031-12-08");
  });

  it("adds an A event and refetches both endpoints", async () => {
    getEvents.mockResolvedValue(eventsResp({ events: [] }));
    createEvent.mockResolvedValue({ id: "n1" });
    render(<TrainingPlan />);
    const name = await screen.findByLabelText("Event name");
    expect(screen.getByLabelText("Priority")).toHaveValue("A");
    await userEvent.type(name, "Cycle tour");
    await userEvent.type(screen.getByLabelText("Event date"), "2027-05-02");
    expect(getEvents).toHaveBeenCalledTimes(1);
    expect(getTrainingPlan).toHaveBeenCalledTimes(1);
    await userEvent.click(screen.getByRole("button", { name: "Add event" }));
    await waitFor(() => expect(createEvent).toHaveBeenCalledWith("Cycle tour", "2027-05-02", "A"));
    await waitFor(() => expect(getEvents).toHaveBeenCalledTimes(2));
    expect(getTrainingPlan).toHaveBeenCalledTimes(2);
  });

  it("shows the 409 detail inline and does not refetch", async () => {
    createEvent.mockRejectedValue(new Error('409 {"detail":"You already have an A event; change or delete it first."}'));
    render(<TrainingPlan />);
    await userEvent.type(await screen.findByLabelText("Event name"), "Second");
    await userEvent.type(screen.getByLabelText("Event date"), "2027-06-01");
    await userEvent.selectOptions(screen.getByLabelText("Priority"), "A");
    await userEvent.click(screen.getByRole("button", { name: "Add event" }));
    expect(await screen.findByText(/already have an A event/)).toBeInTheDocument();
    expect(getEvents).toHaveBeenCalledTimes(1);
  });

  it("shows a generic message for 422", async () => {
    createEvent.mockRejectedValue(new Error("422 whatever"));
    render(<TrainingPlan />);
    await userEvent.type(await screen.findByLabelText("Event name"), "Bad");
    await userEvent.type(screen.getByLabelText("Event date"), "2027-06-01");
    await userEvent.click(screen.getByRole("button", { name: "Add event" }));
    expect(await screen.findByText("Check the name and date")).toBeInTheDocument();
  });

  it("deletes only after an inline Yes", async () => {
    deleteEvent.mockResolvedValue({ ok: true });
    render(<TrainingPlan />);
    await userEvent.click(await screen.findByRole("button", { name: "Delete Local sportive" }));
    expect(deleteEvent).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "No" }));
    expect(deleteEvent).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Delete Local sportive" }));
    expect(screen.getByText("Delete?")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Yes" }));
    await waitFor(() => expect(deleteEvent).toHaveBeenCalledWith("e2"));
    await waitFor(() => expect(getEvents).toHaveBeenCalledTimes(2));
    expect(getTrainingPlan).toHaveBeenCalledTimes(2);
  });
});

describe("errors, gating and unmount", () => {
  it("shows a retry on 502 and recovers", async () => {
    getTrainingPlan.mockRejectedValueOnce(new Error("502 bad gateway"));
    render(<TrainingPlan />);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/Garmin is unavailable/);
    // events still usable
    expect(screen.getByLabelText("Event name")).toBeEnabled();
    await userEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(await screen.findByText(/build gradually/)).toBeInTheDocument();
    expect(getTrainingPlan).toHaveBeenCalledTimes(2);
  });

  it("does not fetch while the section is collapsed, and fetches when opened", async () => {
    localStorage.setItem("fuel.rideSections", JSON.stringify(["plan"]));
    getCyclingForecast.mockResolvedValue({ ride_type: "road", min_hours: 2, best_dates: [], best_windows: [], days: [] });
    getProgression.mockResolvedValue({ weight_trend: [], vo2max: [] });
    render(<CyclingProgress />);
    const toggle = await screen.findByRole("button", { name: /Training plan/ });
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(getTrainingPlan).not.toHaveBeenCalled();
    expect(getEvents).not.toHaveBeenCalled();
    await userEvent.click(toggle);
    await waitFor(() => expect(getTrainingPlan).toHaveBeenCalledTimes(1));
    expect(getEvents).toHaveBeenCalledTimes(1);
  });

  it("does not set state after unmount mid-fetch", async () => {
    let resolvePlan;
    getTrainingPlan.mockReturnValue(new Promise((r) => { resolvePlan = r; }));
    const spy = vi.spyOn(console, "error").mockImplementation(() => {});
    const { unmount } = render(<TrainingPlan />);
    await waitFor(() => expect(getTrainingPlan).toHaveBeenCalled());
    unmount();
    await act(async () => { resolvePlan(plan()); });
    expect(spy).not.toHaveBeenCalled();
    spy.mockRestore();
  });
});

describe("multi-day events", () => {
  const tourPlan = (over = {}) => plan({
    event: { name: "Supported tour", date: "2027-05-02", priority: "A", duration_days: 13, distance_km: 1400, climbing_m: 16000 },
    tour: { days: 13, daily_hours: 5.5, daily_km: 107.7, daily_climbing_m: 1231, source: "event" },
    readiness: {
      block_days: 5, block_hours_per_day: 1.5, tour_daily_hours: 5.5, ratio: 0.27, reaches_target: false,
      note: "The plan's biggest block is 5 days of 1.5 h; the tour needs about 5.5 h a day for 13 days, so expect to arrive short of tour fitness.",
    },
    event_block: { start: "2027-05-02", end: "2027-05-14", days: 13 },
    ...over,
  });

  it("helpers: tour line, days badge and request extras", () => {
    expect(tourLine({ days: 13, daily_hours: 5.5, daily_km: 107.7 })).toBe("Tour: 13 days, about 108 km and 5.5 h a day");
    expect(tourLine({ days: 13, daily_hours: 6, daily_km: null })).toBe("Tour: 13 days, about 6 h a day");
    expect(tourLine(null)).toBe("");
    expect(daysBadge({ duration_days: 13 })).toBe("13 days");
    expect(daysBadge({ duration_days: 1 })).toBe("");
    expect(daysBadge({})).toBe("");
    expect(eventExtras({ days: "1", distance: "", climbing: "" })).toEqual({});
    expect(eventExtras({ days: "13", distance: "1400", climbing: "16000" })).toEqual({ duration_days: 13, distance_km: 1400, climbing_m: 16000 });
    expect(eventExtras({ days: "3", distance: "", climbing: "0" })).toEqual({ duration_days: 3, climbing_m: 0 });
  });

  it("shows the tour line, the readiness note as text and a final tour row", async () => {
    getTrainingPlan.mockResolvedValue(tourPlan({ weeks: makeWeeks(8) }));
    render(<TrainingPlan />);
    expect(await screen.findByTestId("plan-tour")).toHaveTextContent("Tour: 13 days, about 108 km and 5.5 h a day");
    expect(screen.getByTestId("plan-readiness")).toHaveTextContent(/short of tour fitness/);
    const row = screen.getByTestId("plan-tour-row");
    expect(row).toHaveTextContent("Tour: 2 May to 14 May (13 days)");
  });

  it("has no tour line, readiness or tour row for a single-day event", async () => {
    render(<TrainingPlan />);
    await screen.findByTestId("plan-event");
    expect(screen.queryByTestId("plan-tour")).toBeNull();
    expect(screen.queryByTestId("plan-readiness")).toBeNull();
    expect(screen.queryByTestId("plan-tour-row")).toBeNull();
  });

  it("lists a days badge on multi-day events only", async () => {
    getEvents.mockResolvedValue(eventsResp({
      events: [
        { id: "e1", name: "London to Barcelona", date: "2027-05-02", priority: "A", duration_days: 13 },
        { id: "e2", name: "Local sportive", date: "2027-01-24", priority: "B", duration_days: 1 },
      ],
    }));
    render(<TrainingPlan />);
    const list = await screen.findByRole("list", { name: "Target events" });
    expect(within(list).getByText("13 days")).toBeInTheDocument();
    expect(within(list).queryByText("1 days")).toBeNull();
  });

  it("sends days, distance and climbing when given", async () => {
    getEvents.mockResolvedValue(eventsResp({ events: [] }));
    createEvent.mockResolvedValue({ id: "n1" });
    render(<TrainingPlan />);
    await userEvent.type(await screen.findByLabelText("Event name"), "Tour");
    await userEvent.type(screen.getByLabelText("Event date"), "2027-05-02");
    const days = screen.getByLabelText("Days");
    expect(days).toHaveValue(1);
    expect(days).toHaveAttribute("min", "1");
    expect(days).toHaveAttribute("max", "60");
    await userEvent.clear(days);
    await userEvent.type(days, "13");
    await userEvent.type(screen.getByLabelText("Distance km"), "1400");
    await userEvent.type(screen.getByLabelText("Climbing m"), "16000");
    await userEvent.click(screen.getByRole("button", { name: "Add event" }));
    await waitFor(() => expect(createEvent).toHaveBeenCalledWith(
      "Tour", "2027-05-02", "A", { duration_days: 13, distance_km: 1400, climbing_m: 16000 },
    ));
  });
});
