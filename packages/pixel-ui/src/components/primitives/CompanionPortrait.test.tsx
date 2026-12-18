import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { AnimatedPixelSeraph, CompanionPortrait, PixelRmsMeter, PixelWaveform } from "./index";
import { CompanionState } from "../../types";

describe("AnimatedPixelSeraph, CompanionPortrait, PixelRmsMeter, and PixelWaveform", () => {
  it("renders crisp integer-scaled animated pixel sprite SVG across states and RMS", () => {
    const { container, rerender } = render(
      <CompanionPortrait state={CompanionState.Idle} rms={0} size={128} />,
    );
    const sprite = screen.getByRole("img", { name: /Seraph companion/i });
    expect(sprite.tagName.toLowerCase()).toBe("svg");
    expect(sprite).toHaveAttribute("width", "128");
    expect(sprite).toHaveAttribute("height", "128");
    expect(sprite).toHaveAttribute("data-pixel-state", CompanionState.Idle);
    expect(sprite).toHaveClass("px-sprite");
    expect(container.firstChild).toHaveAttribute("data-companion-state", CompanionState.Idle);

    rerender(<CompanionPortrait state={CompanionState.Speaking} rms={0.75} size={56} />);
    const updated = screen.getByRole("img", { name: /Seraph companion/i });
    expect(updated).toHaveAttribute("width", "56");
    expect(updated).toHaveAttribute("height", "56");
    expect(updated).toHaveAttribute("data-pixel-state", CompanionState.Speaking);
    expect(container.firstChild).toHaveAttribute("data-companion-state", CompanionState.Speaking);
    expect(container.firstChild).toHaveStyle({ transform: "translateY(-4px)" });
  });

  it("renders AnimatedPixelSeraph directly in Listening, Thinking, and Alert states", () => {
    const { rerender } = render(<AnimatedPixelSeraph state={CompanionState.Listening} rms={0.6} size={48} />);
    expect(screen.getByRole("img")).toHaveAttribute("data-pixel-state", CompanionState.Listening);

    rerender(<AnimatedPixelSeraph state={CompanionState.Thinking} rms={0} size={48} />);
    expect(screen.getByRole("img")).toHaveAttribute("data-pixel-state", CompanionState.Thinking);

    rerender(<AnimatedPixelSeraph state={CompanionState.Alert} rms={0} size={48} />);
    expect(screen.getByRole("img")).toHaveAttribute("data-pixel-state", CompanionState.Alert);
  });

  it("renders 8 stepped RMS meter bars synced to audio level", () => {
    const { container } = render(<PixelRmsMeter rms={0.5} active />);
    const meter = screen.getByRole("meter", { name: "Voice level" });
    expect(meter).toHaveAttribute("aria-valuenow", "50");
    const litBars = container.querySelectorAll('[data-lit="true"]');
    expect(litBars).toHaveLength(4);
  });

  it("renders 18-bar PixelWaveform synced to RMS and state", () => {
    const { container } = render(<PixelWaveform rms={0.75} state={CompanionState.Listening} />);
    const meter = screen.getByRole("meter", { name: "Voice waveform" });
    expect(meter).toHaveAttribute("aria-valuenow", "75");
    expect(meter).toHaveAttribute("data-waveform-state", CompanionState.Listening);
    expect(container.querySelectorAll(".px-waveform-bar")).toHaveLength(18);
  });
});
