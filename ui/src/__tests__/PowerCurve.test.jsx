import { render, screen, waitFor, act, within } from "@testing-library/react";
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
  getPowerCurve: vi.fn(),
  getEvents: vi.fn().mockResolvedValue({ events: [], profile_goal_fallback: null }),
  createEvent: vi.fn(),
  deleteEvent: vi.fn(),
  getTrainingPlan: vi.fn().mockResolvedValue({ status: "no_event", message: "", weeks: [] }),
  createGarminUploadToken: vi.fn(),
  createMcpKey: vi.fn(),
}));

import { PowerCurve, CyclingProgress } from "../App.jsx";
import { getPowerCurve, getCyclingForecast, getProgression } from "../lib/api";
import {
  loadPowerPrefs, savePowerPrefs, barPercent, formatChange, MAX_POWER_CALLS,
} from "../lib/power";

const effort = (watts, over = {}) => ({
  watts, w_per_kg: +(watts / 100).toFixed(2), activity_id: `a${watts}`,
  date: "2026-09-12", name: "Cornwall Road Cycling", indoor: false, start_offset_s: 10, ...over,
});

const data = (over = {}) => ({
  window: { days: 90 },
  indoor_filter: "all",
  weight_kg: 100,
  current: {
    "5s": effort(824),
    "1min": effort(500, { name: "Zwift Tempo Ride", indoor: true }),
    "20min": effort(217),
  },
  previous: {},
  change: { "5s": { watts: 20, pct: 2.5 }, "20min": { watts: -5, pct: -2.3 }, "1min": null },
  ftp: {
    estimate_w: 206, estimate_w_per_kg: 2.02, basis: "95% of best 20 min (217 W)",
    garmin_ftp_w: 290, garmin_ftp_w_per_kg: 2.85, difference_pct: -29.0,
    note: "No maximal 20-minute effort has been ridden recently.",
  },
  rides: { considered: 90, analysed: 64, without_power: 26, excluded: 0, failed: 0, truncated: false },
  pending_rides: 0,
  complete: true,
  notes: ["Dropouts shorter than 3 s are bridged."],
  ...over,
});

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  getPowerCurve.mockReset();
});
afterEach(() => vi.useRealTimers());

describe("power helpers", () => {
  it("round-trips prefs and rejects junk", () => {
    expect(loadPowerPrefs()).toEqual({ days: 90, indoor: "all" });
    savePowerPrefs({ days: 30, indoor: "indoor" });
    expect(loadPowerPrefs()).toEqual({ days: 30, indoor: "indoor" });
    localStorage.setItem("fuel.powerPrefs", JSON.stringify({ days: 5, indoor: "x" }));
    expect(loadPowerPrefs()).toEqual({ days: 90, indoor: "all" });
    localStorage.setItem("fuel.powerPrefs", "not json");
    expect(loadPowerPrefs()).toEqual({ days: 90, indoor: "all" });
  });
  it("scales bars and formats change", () => {
    expect(barPercent(50, 100)).toBe(50);
    expect(barPercent(null, 100)).toBe(0);
    expect(barPercent(200, 100)).toBe(100);
    expect(formatChange({ watts: 20, pct: 10.5 })).toEqual({ dir: "up", text: "+20 W (+10.5%)" });
    expect(formatChange({ watts: -5, pct: -2 })).toEqual({ dir: "down", text: "−5 W (−2.0%)" });
    expect(formatChange({ watts: 0, pct: 0 }).dir).toBe("flat");
    expect(formatChange(null)).toBeNull();
  });
});

describe("PowerCurve table", () => {
  it("renders watts, W/kg, change and ride names per duration", async () => {
    getPowerCurve.mockResolvedValue(data());
    render(<PowerCurve />);
    const row5 = (await screen.findByText("5 s")).closest("tr");
    expect(within(row5).getByText("824")).toBeInTheDocument();
    expect(within(row5).getByText("8.24")).toBeInTheDocument();
    expect(within(row5).getByText(/\+20 W/)).toBeInTheDocument();
    expect(within(row5).getByText(/Cornwall Road Cycling/)).toBeInTheDocument();
    const row20 = screen.getByText("20 min").closest("tr");
    expect(within(row20).getByText(/−5 W/)).toBeInTheDocument();
    expect(getPowerCurve).toHaveBeenCalledWith(90, "all");
  });

  it("shows no effort for an absent duration", async () => {
    getPowerCurve.mockResolvedValue(data());
    render(<PowerCurve />);
    const row = (await screen.findByText("60 min")).closest("tr");
    expect(within(row).getByText("no effort")).toBeInTheDocument();
    expect(within(row).getAllByText("—").length).toBeGreaterThan(0);
  });

  it("hides the W/kg column when weight is missing", async () => {
    getPowerCurve.mockResolvedValue(data({ weight_kg: null }));
    render(<PowerCurve />);
    await screen.findByText("5 s");
    expect(screen.queryByText("W/kg")).toBeNull();
    expect(screen.queryByText("8.24")).toBeNull();
  });

  it("badges indoor rides only", async () => {
    getPowerCurve.mockResolvedValue(data());
    render(<PowerCurve />);
    await screen.findByText("5 s");
    expect(screen.getAllByText("indoor")).toHaveLength(1);
    expect(within(screen.getByText("1 min").closest("tr")).getByText("indoor")).toBeInTheDocument();
  });

  it("shows an empty state when there are no efforts", async () => {
    getPowerCurve.mockResolvedValue(data({ current: {}, change: {}, ftp: null }));
    render(<PowerCurve />);
    expect(await screen.findByText(/Not enough data yet/)).toBeInTheDocument();
  });

  it("shows the skipped-rides footnote and the notes disclosure", async () => {
    getPowerCurve.mockResolvedValue(data());
    render(<PowerCurve />);
    expect(await screen.findByText(/26 rides skipped \(no power data\)/)).toBeInTheDocument();
    expect(screen.getByText("About these numbers")).toBeInTheDocument();
    expect(screen.getByText(/Dropouts shorter than 3 s/)).toBeInTheDocument();
  });
});

describe("FTP card", () => {
  it("shows estimate, Garmin FTP and the note, framed as a floor", async () => {
    getPowerCurve.mockResolvedValue(data());
    render(<PowerCurve />);
    expect(await screen.findByText("Estimated FTP")).toBeInTheDocument();
    expect(screen.getByText("206 W")).toBeInTheDocument();
    expect(screen.getByText(/95% of best 20 min/)).toBeInTheDocument();
    expect(screen.getByText("Garmin FTP")).toBeInTheDocument();
    expect(screen.getByText("290 W")).toBeInTheDocument();
    expect(screen.getByText(/No maximal 20-minute effort/)).toBeInTheDocument();
    expect(screen.getByText(/not a test result/i)).toBeInTheDocument();
  });

  it("copes with no Garmin FTP", async () => {
    getPowerCurve.mockResolvedValue(data({
      ftp: { estimate_w: 206, estimate_w_per_kg: 2.02, basis: "b", garmin_ftp_w: null, note: null },
    }));
    render(<PowerCurve />);
    expect(await screen.findByText("Garmin FTP")).toBeInTheDocument();
    expect(screen.getByText(/not set/i)).toBeInTheDocument();
  });
});

describe("PowerCurve polling", () => {
  it("keeps asking until complete, rendering partial results", async () => {
    let release;
    getPowerCurve
      .mockResolvedValueOnce(data({ complete: false, pending_rides: 3 }))
      .mockImplementationOnce(() => new Promise((r) => { release = r; }));
    render(<PowerCurve />);
    expect(await screen.findByText(/Analysing rides… 3 left/)).toBeInTheDocument();
    expect(screen.getByText("824")).toBeInTheDocument(); // partial data visible
    await waitFor(() => expect(getPowerCurve).toHaveBeenCalledTimes(2));
    await act(async () => { release(data({ current: { "5s": effort(900) } })); });
    expect(await screen.findByText("900")).toBeInTheDocument();
    expect(screen.queryByText(/Analysing/)).toBeNull();
    expect(getPowerCurve).toHaveBeenCalledTimes(2);
  });

  it("stops after the call cap and offers to continue", async () => {
    getPowerCurve.mockResolvedValue(data({ complete: false, pending_rides: 5 }));
    render(<PowerCurve />);
    await waitFor(() => expect(getPowerCurve).toHaveBeenCalledTimes(MAX_POWER_CALLS));
    await screen.findByRole("button", { name: /continue/i });
    expect(getPowerCurve).toHaveBeenCalledTimes(MAX_POWER_CALLS);
  });

  it("stops on rate_limited and offers a manual retry", async () => {
    getPowerCurve.mockResolvedValue(data({ complete: false, pending_rides: 4, rate_limited: true, notes: ["Garmin rate limit hit."] }));
    render(<PowerCurve />);
    expect((await screen.findAllByText(/Garmin rate limit hit/)).length).toBeGreaterThan(0);
    expect(await screen.findByRole("button", { name: /try again later/i })).toBeInTheDocument();
    expect(getPowerCurve).toHaveBeenCalledTimes(1);
  });

  it("shows the throttle note, not the first (gap-policy) note, when paused", async () => {
    getPowerCurve.mockResolvedValue(data({
      complete: false, pending_rides: 4, throttled: true,
      notes: [
        "Efforts spanning a recording gap or power dropout are not counted.",
        "Downloads are limited to 60 an hour per user to protect your Garmin account: ask again later for the rest.",
      ],
    }));
    render(<PowerCurve />);
    await screen.findByRole("button", { name: /try again later/i });
    const status = screen.getAllByRole("status").map((el) => el.textContent).join(" | ");
    expect(status).toMatch(/Downloads are limited to 60 an hour/);
    expect(status).not.toMatch(/recording gap/);
  });

  it("stops on throttled", async () => {
    getPowerCurve.mockResolvedValue(data({ complete: false, pending_rides: 4, throttled: true }));
    render(<PowerCurve />);
    await screen.findByRole("button", { name: /try again later/i });
    expect(getPowerCurve).toHaveBeenCalledTimes(1);
  });

  it("waits and retries on 429", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    getPowerCurve
      .mockRejectedValueOnce(new Error("429 busy"))
      .mockResolvedValueOnce(data());
    render(<PowerCurve />);
    await waitFor(() => expect(getPowerCurve).toHaveBeenCalledTimes(1));
    expect(getPowerCurve).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(await screen.findByText("824")).toBeInTheDocument();
    expect(getPowerCurve).toHaveBeenCalledTimes(2);
  });

  it("shows an error with retry on 502", async () => {
    getPowerCurve.mockRejectedValueOnce(new Error("502 Garmin unavailable")).mockResolvedValueOnce(data());
    render(<PowerCurve />);
    expect(await screen.findByText(/Couldn't load power data/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: /retry/i }));
    expect(await screen.findByText("824")).toBeInTheDocument();
    expect(getPowerCurve).toHaveBeenCalledTimes(2);
  });

  it("refetches when the filters change and remembers them", async () => {
    getPowerCurve.mockResolvedValue(data());
    render(<PowerCurve />);
    await screen.findByText("824");
    await userEvent.click(screen.getByRole("button", { name: "Indoor" }));
    await waitFor(() => expect(getPowerCurve).toHaveBeenLastCalledWith(90, "indoor"));
    await userEvent.click(screen.getByRole("button", { name: "30d" }));
    await waitFor(() => expect(getPowerCurve).toHaveBeenLastCalledWith(30, "indoor"));
    expect(loadPowerPrefs()).toEqual({ days: 30, indoor: "indoor" });
    expect(screen.getByRole("button", { name: "Indoor" })).toHaveAttribute("aria-pressed", "true");
  });

  it("does not call again or set state after unmount mid-poll", async () => {
    let release;
    getPowerCurve
      .mockImplementationOnce(() => new Promise((r) => { release = r; }))
      .mockResolvedValue(data());
    const err = vi.spyOn(console, "error").mockImplementation(() => {});
    const { unmount } = render(<PowerCurve />);
    await waitFor(() => expect(getPowerCurve).toHaveBeenCalledTimes(1));
    unmount();
    await act(async () => { release(data({ complete: false, pending_rides: 3 })); });
    await new Promise((r) => setTimeout(r, 20));
    expect(getPowerCurve).toHaveBeenCalledTimes(1);
    expect(err).not.toHaveBeenCalled();
    err.mockRestore();
  });
});

describe("Ride tab wiring", () => {
  it("shows a Power section between Fitness and Weight trend", async () => {
    getCyclingForecast.mockResolvedValue({ error: "location_not_set" });
    getProgression.mockResolvedValue({ vo2max: [], weight_trend: [], recent_rides: [] });
    getPowerCurve.mockResolvedValue(data());
    render(<CyclingProgress />);
    const power = await screen.findByRole("button", { name: /^.?s*Power$/ });
    const titles = screen.getAllByRole("button", { expanded: true }).map((b) => b.textContent);
    const iF = titles.findIndex((t) => t.includes("Fitness"));
    const iP = titles.findIndex((t) => t.includes("Power"));
    const iW = titles.findIndex((t) => t.includes("Weight trend"));
    expect(power).toBeInTheDocument();
    expect(iF).toBeLessThan(iP);
    expect(iP).toBeLessThan(iW);
    expect(await screen.findByText("824")).toBeInTheDocument();
  });
});
