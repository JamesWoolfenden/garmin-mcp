import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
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
  getProfile: vi.fn(),
  updateProfile: vi.fn(),
  createMcpKey: vi.fn(),
  createGarminUploadToken: vi.fn(),
}));

import { Settings } from "../App.jsx";
import { getProfile, updateProfile } from "../lib/api";

const PROFILE = {
  kcal_target: 2000,
  nudge_times: ["08:00"],
  coach_notes: "Bad left knee",
};

async function openSettings(user) {
  render(<Settings />);
  await user.click(screen.getByRole("button", { name: "Edit" }));
  return screen.findByLabelText(/Notes about me/);
}

describe("Notes about me", () => {
  beforeEach(() => {
    getProfile.mockReset().mockResolvedValue(PROFILE);
    updateProfile.mockReset().mockImplementation(async (d) => {
      const next = { ...PROFILE, ...d };
      getProfile.mockResolvedValue(next);
      return next;
    });
  });

  it("renders a labelled textarea with the hint, maxLength 1000 and the saved notes", async () => {
    const user = userEvent.setup();
    const box = await openSettings(user);
    expect(box.tagName).toBe("TEXTAREA");
    expect(box).toHaveAttribute("maxLength", "1000");
    expect(
      screen.getByText(/Anything your advisor should know: strengths, weaknesses, injuries, kit, what you want from the plan/)
    ).toBeInTheDocument();
    await vi.waitFor(() => expect(box).toHaveValue("Bad left knee"));
  });

  it("counts characters live", async () => {
    const user = userEvent.setup();
    const box = await openSettings(user);
    await vi.waitFor(() => expect(box).toHaveValue("Bad left knee"));
    expect(screen.getByText("13 / 1000")).toBeInTheDocument();
    await user.clear(box);
    await user.type(box, "abcde");
    expect(screen.getByText("5 / 1000")).toBeInTheDocument();
  });

  it("saves the trimmed notes with the profile, and sends an empty string to clear", async () => {
    const user = userEvent.setup();
    const box = await openSettings(user);
    await vi.waitFor(() => expect(box).toHaveValue("Bad left knee"));
    await user.clear(box);
    await user.type(box, "  Strong climber  ");
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(updateProfile).toHaveBeenCalledTimes(1);
    expect(updateProfile.mock.calls[0][0].coach_notes).toBe("Strong climber");

    await user.click(screen.getByRole("button", { name: "Edit" }));
    const again = await screen.findByLabelText(/Notes about me/);
    await vi.waitFor(() => expect(again).toHaveValue("Strong climber"));
    await user.clear(again);
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(updateProfile.mock.calls[1][0].coach_notes).toBe("");
  });
});
