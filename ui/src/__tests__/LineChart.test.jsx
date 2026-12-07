import { render, screen } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";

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
  getEvents: vi.fn().mockResolvedValue({ events: [], profile_goal_fallback: null }),
  createEvent: vi.fn(),
  deleteEvent: vi.fn(),
  getTrainingPlan: vi.fn().mockResolvedValue({ status: "no_event", message: "", weeks: [] }),
  createGarminUploadToken: vi.fn(),
  createMcpKey: vi.fn(),
}));

import { CyclingProgress, LineChart } from "../App.jsx";
import { getCyclingForecast, getProgression } from "../lib/api";
import { niceTicks, shortDate } from "../lib/chart";

describe("niceTicks", () => {
  it("rounds to friendly values that cover the data", () => {
    const t = niceTicks(61.3, 64.2);
    expect(t.ticks[0]).toBeLessThanOrEqual(61.3);
    expect(t.ticks.at(-1)).toBeGreaterThanOrEqual(64.2);
    expect(t.ticks).toEqual([61, 62, 63, 64, 65]);
    expect(t.decimals).toBe(0);
  });

  it("gives a flat series a band so it is not drawn on an edge", () => {
    const t = niceTicks(50, 50);
    expect(t.lo).toBeLessThan(50);
    expect(t.hi).toBeGreaterThan(50);
  });

  it("uses decimals for small ranges", () => {
    const t = niceTicks(81.2, 81.9);
    expect(t.decimals).toBeGreaterThanOrEqual(1);
  });
});

describe("shortDate", () => {
  it("formats an ISO date and tolerates junk", () => {
    expect(shortDate("2026-10-29")).toBe("29 Oct");
    expect(shortDate("2026-09-01")).toMatch(/^1 Sep/); // "Sep" or "Sept" depending on ICU
    expect(shortDate("nope")).toBe("");
  });
});

describe("LineChart", () => {
  const data = [
    { date: "2026-09-01", y: 48 },
    { date: "2026-10-01", y: 50 },
    { date: "2026-11-01", y: 52 },
  ];

  it("shows y-axis values and start/end dates", () => {
    render(<LineChart data={data} label="VO2max" />);
    expect(screen.getByRole("img", {
      name: `VO2max: 48 on ${shortDate("2026-09-01")} to 52 on ${shortDate("2026-11-01")}`,
    })).toBeInTheDocument();
    expect(screen.getByText("48")).toBeInTheDocument();
    expect(screen.getByText("52")).toBeInTheDocument();
    expect(screen.getByText(shortDate("2026-09-01"))).toBeInTheDocument();
    expect(screen.getByText("1 Nov")).toBeInTheDocument();
  });

  it("says so when there is too little data", () => {
    render(<LineChart data={[{ date: "2026-09-01", y: 48 }]} />);
    expect(screen.getByText("Not enough data yet.")).toBeInTheDocument();
  });

  it("ignores points with no usable date or value", () => {
    render(<LineChart data={[...data, { date: "bad", y: 60 }, { date: "2026-11-02", y: null }]} />);
    expect(screen.getByText("1 Nov")).toBeInTheDocument();
  });
});

describe("Ride tab progress charts", () => {
  beforeEach(() => {
    localStorage.clear();
    getCyclingForecast.mockReset().mockResolvedValue({ ride_type: "road", min_hours: 2, best_dates: [], best_windows: [], days: [] });
  });

  it("draws VO2max and weight with dates from the API data", async () => {
    getProgression.mockReset().mockResolvedValue({
      vo2max: [
        { date: "2026-09-01", vo2max: 48 },
        { date: "2026-11-01", vo2max: 52 },
      ],
      weight_trend: [
        { week_start: "2026-10-12", week_end: "2026-10-18", avg_weight_kg: 102.4, change_from_prev_week_kg: null },
        { week_start: "2026-11-23", week_end: "2026-11-29", avg_weight_kg: 101.1, change_from_prev_week_kg: -0.4 },
      ],
    });
    render(<CyclingProgress />);
    expect(await screen.findByRole("img", { name: new RegExp(`VO2max: 48 on ${shortDate("2026-09-01")}`) })).toBeInTheDocument();
    expect(screen.getByRole("img", { name: /Weight: .* kg on 18 Oct to .* kg on 29 Nov/ })).toBeInTheDocument();
  });
});
