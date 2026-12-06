import { render, screen } from "@testing-library/react";
import { describe, it, expect, vi } from "vitest";

vi.mock("../firebase", () => ({
  auth: {},
  signInWithGoogle: vi.fn(),
  signInWithEmail: vi.fn(),
  registerWithEmail: vi.fn(),
  signOutUser: vi.fn(),
  getIdToken: vi.fn().mockResolvedValue("test-token"),
}));

vi.mock("../hooks/useAuth", () => ({
  useAuth: vi.fn().mockReturnValue({ uid: "test-user", email: "test@example.com" }),
}));

import App from "../App.jsx";

const mockApi = vi.hoisted(() => ({ getBalance: vi.fn() }));

vi.mock("../lib/api", () => ({
  logFood: vi.fn(),
  getTodayFood: vi.fn().mockResolvedValue({ entries: [], total_kcal: 0 }),
  deleteFood: vi.fn(),
  deleteActivity: vi.fn(),
  getBalance: mockApi.getBalance,
  getProfile: vi.fn().mockResolvedValue({ kcal_target: 2000, nudge_times: ["08:00", "13:00"] }),
  updateProfile: vi.fn().mockResolvedValue({}),
  sendChat: vi.fn(),
  createGarminUploadToken: vi.fn().mockResolvedValue({ token: "test-token" }),
  subscribePush: vi.fn(),
  unsubscribePush: vi.fn(),
}));

Object.defineProperty(navigator, "serviceWorker", {
  value: {
    register: vi.fn().mockResolvedValue({
      pushManager: { getSubscription: vi.fn().mockResolvedValue(null) },
    }),
    ready: Promise.resolve({
      pushManager: { subscribe: vi.fn() },
    }),
  },
  writable: true,
});

Object.defineProperty(window, "PushManager", { value: {}, writable: true });
Object.defineProperty(window, "Notification", {
  value: { requestPermission: vi.fn().mockResolvedValue("granted") },
  writable: true,
});

const balanceWith = (manual_activities) => ({
  kcal_in: 0,
  kcal_burned: 0,
  kcal_target: 2000,
  status: "on_track",
  recommendation: "Looking good.",
  readiness: null,
  manual_activities,
});

describe("possible duplicate badge on manual activities", () => {
  it("shows the badge with an explanatory title when possible_duplicate is true", async () => {
    mockApi.getBalance.mockResolvedValue(
      balanceWith([{ id: "a1", name: "road biking session", kcal: 400, possible_duplicate: true }])
    );
    render(<App />);
    const badge = await screen.findByText("possible duplicate");
    expect(badge).toBeInTheDocument();
    expect(badge).toHaveAttribute("title", expect.stringMatching(/may be double-counted/));
  });

  it("shows no badge when possible_duplicate is false or absent", async () => {
    mockApi.getBalance.mockResolvedValue(
      balanceWith([
        { id: "a2", name: "swimming", kcal: 300, possible_duplicate: false },
        { id: "a3", name: "yoga", kcal: 100 },
      ])
    );
    render(<App />);
    await screen.findByText("swimming");
    expect(screen.getByText("yoga")).toBeInTheDocument();
    expect(screen.queryByText("possible duplicate")).not.toBeInTheDocument();
  });
});
