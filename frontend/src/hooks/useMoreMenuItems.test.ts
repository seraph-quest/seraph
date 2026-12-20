import { renderHook } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { useMoreMenuItems, type MoreMenuItemsInputs } from "./useMoreMenuItems";
import type { CockpitSection } from "../stores/cockpitLayoutStore";

function makeInputs(overrides: Partial<MoreMenuItemsInputs> = {}): MoreMenuItemsInputs {
  return {
    activeSection: "home" as CockpitSection,
    chatDockOpen: true,
    setChatDockOpen: vi.fn(),
    newSession: vi.fn(),
    onboardingCompleted: true,
    onSkipOnboarding: undefined,
    handleSkipOnboarding: vi.fn(async () => {}),
    setQuestPanelOpen: vi.fn(),
    setPaletteOpen: vi.fn(),
    studio: {
      setStudioOpen: vi.fn(),
      setStudioSelectedId: vi.fn(),
      studioEntries: [],
    } as unknown as MoreMenuItemsInputs["studio"],
    visiblePaneCount: 5,
    setAdvancedWorkspaceOpen: vi.fn(),
    setWindowsMenuOpen: vi.fn(),
    ...overrides,
  };
}

describe("useMoreMenuItems", () => {
  it("builds the base menu items in order", () => {
    const { result } = renderHook(() => useMoreMenuItems(makeInputs()));
    expect(result.current.map((item) => item.id)).toEqual([
      "toggle-chat",
      "start-fresh",
      "priorities",
      "palette",
      "studio",
      "windows",
    ]);
  });

  it("reflects the conversation dock state in the toggle label", () => {
    const { result } = renderHook(() => useMoreMenuItems(makeInputs({ chatDockOpen: true })));
    expect(result.current.find((item) => item.id === "toggle-chat")?.label).toBe("Hide conversation");
    const { result: closed } = renderHook(() => useMoreMenuItems(makeInputs({ chatDockOpen: false })));
    expect(closed.current.find((item) => item.id === "toggle-chat")?.label).toBe("Show conversation");
  });

  it("omits the priorities item on the goals section", () => {
    const { result } = renderHook(() => useMoreMenuItems(makeInputs({ activeSection: "goals" as CockpitSection })));
    expect(result.current.some((item) => item.id === "priorities")).toBe(false);
  });

  it("adds skip-onboarding only when onboarding is incomplete and a handler is present", () => {
    const { result } = renderHook(() =>
      useMoreMenuItems(makeInputs({ onboardingCompleted: false, onSkipOnboarding: () => {} })),
    );
    expect(result.current.some((item) => item.id === "skip-onboarding")).toBe(true);
    const { result: done } = renderHook(() =>
      useMoreMenuItems(makeInputs({ onboardingCompleted: true, onSkipOnboarding: () => {} })),
    );
    expect(done.current.some((item) => item.id === "skip-onboarding")).toBe(false);
  });

  it("opens the studio with the first entry selected", () => {
    const setStudioOpen = vi.fn();
    const setStudioSelectedId = vi.fn();
    const studio = {
      setStudioOpen,
      setStudioSelectedId,
      studioEntries: [{ id: "ext-1" }],
    } as unknown as MoreMenuItemsInputs["studio"];
    const { result } = renderHook(() => useMoreMenuItems(makeInputs({ studio })));
    result.current.find((item) => item.id === "studio")?.onSelect();
    expect(setStudioSelectedId).toHaveBeenCalledWith("ext-1");
    expect(setStudioOpen).toHaveBeenCalledWith(true);
  });

  it("opens advanced workspace and the windows menu together", () => {
    const setAdvancedWorkspaceOpen = vi.fn();
    const setWindowsMenuOpen = vi.fn();
    const { result } = renderHook(() =>
      useMoreMenuItems(makeInputs({ setAdvancedWorkspaceOpen, setWindowsMenuOpen })),
    );
    result.current.find((item) => item.id === "windows")?.onSelect();
    expect(setAdvancedWorkspaceOpen).toHaveBeenCalledWith(true);
    expect(setWindowsMenuOpen).toHaveBeenCalledWith(true);
  });
});