import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { OnboardingDock, type OnboardingDockProps } from "./OnboardingDock";

function onboardingDockProps(overrides: Partial<OnboardingDockProps> = {}): OnboardingDockProps {
  return {
    onboardingCompleted: false,
    canSkipOnboarding: true,
    noticeDismissed: false,
    actionStatus: null,
    onSkip: vi.fn(),
    onDismissNotice: vi.fn(),
    ...overrides,
  };
}

describe("OnboardingDock", () => {
  it("renders the onboarding banner with skip and dismiss controls while onboarding is active", () => {
    render(<OnboardingDock {...onboardingDockProps()} />);
    expect(screen.getByRole("group", { name: "Onboarding actions" })).toBeInTheDocument();
    expect(screen.getByText("Seraph is asking a few questions to get to know you.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Skip onboarding" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Dismiss onboarding notice" })).toBeInTheDocument();
  });

  it("shows the action status inside the banner while an onboarding action is in flight", () => {
    render(<OnboardingDock {...onboardingDockProps({ actionStatus: "Skipping onboarding…" })} />);
    expect(screen.getByRole("group", { name: "Onboarding actions" })).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("Skipping onboarding…");
  });

  it("renders only the status banner when onboarding is finished but a status is set", () => {
    render(<OnboardingDock {...onboardingDockProps({ onboardingCompleted: true, actionStatus: "Working…" })} />);
    expect(screen.queryByRole("group", { name: "Onboarding actions" })).not.toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent("Working…");
  });

  it("renders nothing when onboarding is finished and no status is set", () => {
    const { container } = render(<OnboardingDock {...onboardingDockProps({ onboardingCompleted: true })} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("hides the banner once the notice is dismissed even while onboarding is active", () => {
    render(<OnboardingDock {...onboardingDockProps({ noticeDismissed: true })} />);
    expect(screen.queryByRole("group", { name: "Onboarding actions" })).not.toBeInTheDocument();
  });

  it("calls onSkip when Skip onboarding is pressed", () => {
    const onSkip = vi.fn();
    render(<OnboardingDock {...onboardingDockProps({ onSkip })} />);
    fireEvent.click(screen.getByRole("button", { name: "Skip onboarding" }));
    expect(onSkip).toHaveBeenCalledTimes(1);
  });

  it("calls onDismissNotice when the dismiss control is pressed", () => {
    const onDismissNotice = vi.fn();
    render(<OnboardingDock {...onboardingDockProps({ onDismissNotice })} />);
    fireEvent.click(screen.getByRole("button", { name: "Dismiss onboarding notice" }));
    expect(onDismissNotice).toHaveBeenCalledTimes(1);
  });
});