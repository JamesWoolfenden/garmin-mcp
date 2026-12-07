import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, it, expect, vi, beforeEach } from "vitest";

const mocks = vi.hoisted(() => ({
  getBalance: vi.fn(),
  useAuth: vi.fn(),
  sendVerificationEmail: vi.fn(),
  refreshEmailVerified: vi.fn(),
  signOutUser: vi.fn(),
}));

vi.mock("../firebase", () => ({
  auth: {},
  signInWithGoogle: vi.fn(),
  signInWithEmail: vi.fn(),
  registerWithEmail: vi.fn(),
  signOutUser: mocks.signOutUser,
  getIdToken: vi.fn().mockResolvedValue("test-token"),
  sendVerificationEmail: mocks.sendVerificationEmail,
  refreshEmailVerified: mocks.refreshEmailVerified,
}));

vi.mock("../hooks/useAuth", () => ({ useAuth: mocks.useAuth }));

vi.mock("../lib/api", () => ({
  logFood: vi.fn(),
  getTodayFood: vi.fn().mockResolvedValue({ entries: [], total_kcal: 0 }),
  deleteFood: vi.fn(),
  getBalance: mocks.getBalance,
  getProfile: vi.fn().mockResolvedValue({ kcal_target: 2000, nudge_times: ["08:00"] }),
  updateProfile: vi.fn().mockResolvedValue({}),
  sendChat: vi.fn(),
  createGarminUploadToken: vi.fn(),
  subscribePush: vi.fn(),
  unsubscribePush: vi.fn(),
}));

Object.defineProperty(navigator, "serviceWorker", {
  value: {
    register: vi.fn().mockResolvedValue({
      pushManager: { getSubscription: vi.fn().mockResolvedValue(null) },
    }),
    ready: Promise.resolve({ pushManager: { subscribe: vi.fn() } }),
  },
  writable: true,
});
Object.defineProperty(window, "PushManager", { value: {}, writable: true });

import App from "../App.jsx";

const BALANCE = {
  kcal_in: 0, kcal_burned: 0, kcal_target: 2000, status: "on_track",
  recommendation: "Looking good.", readiness: null,
};

describe("email verification gate", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.getBalance.mockResolvedValue(BALANCE);
  });

  it("shows the verify screen and makes no API calls for an unverified user", async () => {
    mocks.useAuth.mockReturnValue({ uid: "u", email: "a@x.com", emailVerified: false });
    render(<App />);
    expect(await screen.findByText("Verify your email")).toBeInTheDocument();
    expect(screen.getByText(/a@x\.com/)).toBeInTheDocument();
    expect(mocks.getBalance).not.toHaveBeenCalled();
  });

  it("Resend email calls the helper, then cools down", async () => {
    mocks.useAuth.mockReturnValue({ uid: "u", email: "a@x.com", emailVerified: false });
    mocks.sendVerificationEmail.mockResolvedValue();
    render(<App />);
    await userEvent.click(await screen.findByRole("button", { name: "Resend email" }));
    expect(mocks.sendVerificationEmail).toHaveBeenCalledTimes(1);
    expect(await screen.findByText(/Email sent/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Resend email \(\d+s\)/ })).toBeDisabled();
  });

  it("shows a distinct message on auth/too-many-requests", async () => {
    mocks.useAuth.mockReturnValue({ uid: "u", email: "a@x.com", emailVerified: false });
    mocks.sendVerificationEmail.mockRejectedValue({ code: "auth/too-many-requests" });
    render(<App />);
    await userEvent.click(await screen.findByRole("button", { name: "Resend email" }));
    expect(await screen.findByText(/Too many requests/)).toBeInTheDocument();
  });

  it("'I've verified' reloads and refreshes, then shows the app", async () => {
    const user = { uid: "u", email: "a@x.com", emailVerified: false };
    mocks.useAuth.mockReturnValue(user);
    // refreshEmailVerified = reload + getIdToken(true); Firebase mutates the user in place
    mocks.refreshEmailVerified.mockImplementation(async () => {
      user.emailVerified = true;
      return true;
    });
    render(<App />);
    await userEvent.click(await screen.findByRole("button", { name: "I've verified, continue" }));
    expect(mocks.refreshEmailVerified).toHaveBeenCalledTimes(1);
    expect(await screen.findByText("Looking good.")).toBeInTheDocument();
    expect(mocks.getBalance).toHaveBeenCalled();
  });

  it("stays on the verify screen with a message if still unverified", async () => {
    mocks.useAuth.mockReturnValue({ uid: "u", email: "a@x.com", emailVerified: false });
    mocks.refreshEmailVerified.mockResolvedValue(false);
    render(<App />);
    await userEvent.click(await screen.findByRole("button", { name: "I've verified, continue" }));
    expect(await screen.findByText(/Not verified yet/)).toBeInTheDocument();
    expect(mocks.getBalance).not.toHaveBeenCalled();
  });

  it("Sign out calls signOutUser", async () => {
    mocks.useAuth.mockReturnValue({ uid: "u", email: "a@x.com", emailVerified: false });
    const reload = vi.fn();
    Object.defineProperty(window, "location", { value: { ...window.location, reload }, writable: true });
    render(<App />);
    await userEvent.click(await screen.findByRole("button", { name: "Sign out" }));
    expect(mocks.signOutUser).toHaveBeenCalled();
  });

  it("a verified user sees the app", async () => {
    mocks.useAuth.mockReturnValue({ uid: "u", email: "a@x.com", emailVerified: true });
    render(<App />);
    expect(await screen.findByText("Looking good.")).toBeInTheDocument();
    expect(screen.queryByText("Verify your email")).not.toBeInTheDocument();
  });

  it("a user object without emailVerified (e.g. Google) is not gated", async () => {
    mocks.useAuth.mockReturnValue({ uid: "u", email: "a@x.com" });
    render(<App />);
    await waitFor(() => expect(mocks.getBalance).toHaveBeenCalled());
    expect(screen.queryByText("Verify your email")).not.toBeInTheDocument();
  });
});
