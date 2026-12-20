import { act, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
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
    expect(sprite).toHaveAttribute("shape-rendering", "geometricPrecision");
    expect(sprite).toHaveAttribute("data-pixel-state", CompanionState.Idle);
    expect(sprite).not.toHaveClass("px-sprite");
    expect(sprite).toHaveClass("px-pixel-seraph");
    const spriteImage = sprite.querySelector("image");
    expect(spriteImage).not.toBeNull();
    expect(spriteImage).toHaveAttribute("x", "0");
    expect(spriteImage).toHaveAttribute("y", "0");
    expect(spriteImage).toHaveAttribute("width", "64");
    expect(spriteImage).toHaveAttribute("height", "64");
    expect(spriteImage).toHaveStyle({ imageRendering: "auto" });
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

  it("cycles through multiple distinct living pixel frames per companion state", () => {
    vi.useFakeTimers();
    try {
      const states: Array<[CompanionState, number]> = [
        [CompanionState.Idle, 560],
        [CompanionState.Listening, 200],
        [CompanionState.Thinking, 240],
        [CompanionState.Speaking, 190],
        [CompanionState.Alert, 280],
      ];
      const { rerender } = render(<AnimatedPixelSeraph state={CompanionState.Idle} size={64} />);

      for (const [state, stepMs] of states) {
        rerender(<AnimatedPixelSeraph state={state} size={64} />);
        const img = screen.getByRole("img").querySelector("image");
        const firstHref = img?.getAttribute("href");
        expect(firstHref).toBeTruthy();

        act(() => {
          vi.advanceTimersByTime(stepMs);
        });
        const secondHref = img?.getAttribute("href");
        expect(secondHref).toBeTruthy();
        expect(secondHref).not.toBe(firstHref);
      }
    } finally {
      vi.useRealTimers();
    }
  });

  it("renders 8 stepped RMS meter bars synced to audio level", () => {
    const { container } = render(<PixelRmsMeter rms={0.5} active />);
    const meter = screen.getByRole("meter", { name: "Voice level" });
    expect(meter).toHaveAttribute("aria-valuenow", "50");
    const litBars = container.querySelectorAll('[data-lit="true"]');
    expect(litBars).toHaveLength(4);
  });

  it("renders flat silent bars in Idle and Alert and responds to RMS in Listening", () => {
    vi.useFakeTimers();
    try {
      const { container, rerender } = render(<PixelWaveform rms={0.4} state={CompanionState.Idle} />);
      act(() => {
        vi.advanceTimersByTime(1000);
      });
      const idleBars = Array.from(container.querySelectorAll<HTMLElement>(".px-waveform-bar"));
      expect(idleBars).toHaveLength(18);
      expect(idleBars.every((bar) => bar.style.height === "4px" && bar.dataset.active === "false")).toBe(true);

      rerender(<PixelWaveform rms={0.4} state={CompanionState.Alert} />);
      act(() => {
        vi.advanceTimersByTime(1000);
      });
      const alertBars = Array.from(container.querySelectorAll<HTMLElement>(".px-waveform-bar"));
      expect(alertBars.every((bar) => bar.style.height === "4px" && bar.dataset.active === "false")).toBe(true);

      rerender(<PixelWaveform rms={0.75} state={CompanionState.Listening} />);
      const activeBars = Array.from(container.querySelectorAll<HTMLElement>(".px-waveform-bar"));
      expect(activeBars.some((bar) => Number.parseInt(bar.style.height, 10) > 4)).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });

  it("walks gently during Idle patrol when walkRangePx is set and snaps to center when Listening", () => {
    vi.useFakeTimers();
    try {
      const { container, rerender } = render(
        <CompanionPortrait state={CompanionState.Idle} size={64} walkRangePx={56} showGroundShadow />,
      );
      expect(container.querySelector(".px-ground-shadow")).toBeInTheDocument();
      expect(container.firstChild).toHaveAttribute("data-companion-activity", "stand");

      act(() => {
        vi.advanceTimersByTime(180 * 14);
      });
      expect(container.firstChild).toHaveAttribute("data-companion-activity", "walk_right");
      expect((container.firstChild as HTMLElement).style.transform).toContain("translateX(");

      rerender(
        <CompanionPortrait state={CompanionState.Listening} rms={0.2} size={64} walkRangePx={56} showGroundShadow />,
      );
      expect(container.firstChild).toHaveAttribute("data-companion-activity", "stand");
      expect((container.firstChild as HTMLElement).style.transform).not.toContain("translateX(");
    } finally {
      vi.useRealTimers();
    }
  });
});
