import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { CompanionPortrait, PixelRmsMeter, PixelWaveform } from "./index";
import { CompanionState } from "../../types";

describe("CompanionPortrait and PixelRmsMeter", () => {
  it("renders integer-scaled pixel sprites and reacts to state + RMS", () => {
    const { container, rerender } = render(
      <CompanionPortrait state={CompanionState.Idle} rms={0} size={128} />,
    );
    const img = screen.getByRole("img");
    expect(img).toHaveAttribute("width", "128");
    expect(img).toHaveAttribute("height", "128");
    expect(img).toHaveClass("px-sprite");
    expect(container.firstChild).toHaveAttribute("data-companion-state", CompanionState.Idle);

    rerender(<CompanionPortrait state={CompanionState.Speaking} rms={0.75} size={64} />);
    const updatedImg = screen.getByRole("img");
    expect(updatedImg).toHaveAttribute("width", "64");
    expect(updatedImg).toHaveAttribute("height", "64");
    expect(container.firstChild).toHaveAttribute("data-companion-state", CompanionState.Speaking);
    expect(container.firstChild).toHaveStyle({ transform: "translateY(-4px)" });
  });

  it("renders 8 stepped RMS meter bars synced to audio level", () => {
    const { container } = render(<PixelRmsMeter rms={0.5} active />);
    const meter = screen.getByRole("meter", { name: "Voice level" });
    expect(meter).toHaveAttribute("aria-valuenow", "50");
    const litBars = container.querySelectorAll('[data-lit="true"]');
    expect(litBars).toHaveLength(4);
  });

  it("renders 16-bar symmetric PixelWaveform synced to RMS and state", () => {
    const { container } = render(<PixelWaveform rms={0.75} state={CompanionState.Listening} />);
    const meter = screen.getByRole("meter", { name: "Voice waveform" });
    expect(meter).toHaveAttribute("aria-valuenow", "75");
    expect(meter).toHaveAttribute("data-waveform-state", CompanionState.Listening);
    expect(container.querySelectorAll(".px-waveform-bar")).toHaveLength(16);
  });
});
