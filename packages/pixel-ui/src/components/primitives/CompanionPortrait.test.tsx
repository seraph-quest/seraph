import { act, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { AnimatedPixelSeraph, CompanionPortrait, PixelRmsMeter, PixelWaveform } from "./index";
import { CompanionState } from "../../types";

describe("AnimatedPixelSeraph, CompanionPortrait, PixelRmsMeter, and PixelWaveform", () => {
  it("renders crisp kinetic Male 6-Winged Marble Angel SVG layers across states and RMS", () => {
    const { container, rerender } = render(
      <CompanionPortrait state={CompanionState.Idle} rms={0} size={140} />,
    );
    const sprite = screen.getByRole("img", { name: /Seraph companion/i });
    expect(sprite.tagName.toLowerCase()).toBe("svg");
    expect(sprite).toHaveAttribute("width", "140");
    expect(sprite).toHaveAttribute("height", "140");
    expect(sprite).toHaveAttribute("shape-rendering", "geometricPrecision");
    expect(sprite).toHaveAttribute("data-pixel-state", CompanionState.Idle);
    expect(sprite).not.toHaveClass("px-sprite");
    expect(sprite).toHaveClass("px-pixel-seraph");
    const lightImg = sprite.querySelector("image.px-angel-img--light");
    const darkImg = sprite.querySelector("image.px-angel-img--dark");
    expect(lightImg).not.toBeNull();
    expect(darkImg).not.toBeNull();
    expect(sprite.querySelector('[data-layer="vernier-ring"]')).not.toBeNull();
    expect(sprite.querySelector('[data-layer="platonic-wireframe"]')).not.toBeNull();
    const angelBody = sprite.querySelector('[data-layer="angel-body"]');
    expect(angelBody).not.toBeNull();
    expect(angelBody?.querySelector('[data-layer="wing-rays"]')).not.toBeNull();
    expect(angelBody?.querySelector('[data-layer="solar-core"]')).not.toBeNull();
    expect(angelBody?.querySelector(".px-angel-core--light")).not.toBeNull();
    expect(angelBody?.querySelector(".px-angel-core--dark")).not.toBeNull();
    expect(sprite.querySelector(".px-angel-core-spin")).not.toBeNull();
    expect(container.firstChild).toHaveAttribute("data-companion-state", CompanionState.Idle);
    expect(container.firstChild).toHaveAttribute("data-paused", "false");
    expect(container.firstChild).toHaveAttribute("data-reduced-motion", "false");

    rerender(<CompanionPortrait state={CompanionState.Speaking} rms={0.75} size={72} />);
    const updated = screen.getByRole("img", { name: /Seraph companion/i });
    expect(updated).toHaveAttribute("width", "72");
    expect(updated).toHaveAttribute("height", "72");
    expect(updated).toHaveAttribute("data-pixel-state", CompanionState.Speaking);
    expect(updated.querySelector('[data-layer="harmonic-ring"]')).not.toBeNull();
    expect(container.firstChild).toHaveAttribute("data-companion-state", CompanionState.Speaking);
    expect(container.firstChild).toHaveStyle({ transform: "translateY(-4px)" });
  });

  it("renders AnimatedPixelSeraph directly in Listening, Thinking, and Alert states and compact SeraphMark at 28px", () => {
    const { rerender } = render(<AnimatedPixelSeraph state={CompanionState.Listening} rms={0.6} size={48} />);
    const listeningSvg = screen.getByRole("img");
    expect(listeningSvg).toHaveAttribute("data-pixel-state", CompanionState.Listening);
    expect(listeningSvg.querySelector('[data-layer="harmonic-ring"]')).not.toBeNull();

    rerender(<AnimatedPixelSeraph state={CompanionState.Thinking} rms={0} size={48} />);
    expect(screen.getByRole("img")).toHaveAttribute("data-pixel-state", CompanionState.Thinking);

    rerender(<AnimatedPixelSeraph state={CompanionState.Alert} rms={0} size={48} />);
    const alertSvg = screen.getByRole("img");
    expect(alertSvg).toHaveAttribute("data-pixel-state", CompanionState.Alert);
    expect(alertSvg.querySelector('[data-layer="alert-lock"]')).not.toBeNull();

    rerender(<AnimatedPixelSeraph state={CompanionState.Idle} rms={0} size={28} />);
    const compactSvg = screen.getByRole("img");
    expect(compactSvg).toHaveAttribute("width", "28");
    expect(compactSvg.querySelector("image")).toBeNull();
  });

  it("freezes kinetic animations when prefers-reduced-motion changes live", () => {
    const listeners = new Set<(event: MediaQueryListEvent) => void>();
    const originalMatchMedia = window.matchMedia;
    window.matchMedia = vi.fn().mockImplementation((query: string) => ({
      matches: false,
      media: query,
      addEventListener: (_: string, cb: (event: MediaQueryListEvent) => void) => listeners.add(cb),
      removeEventListener: (_: string, cb: (event: MediaQueryListEvent) => void) => listeners.delete(cb),
    })) as typeof window.matchMedia;
    try {
      render(<CompanionPortrait state={CompanionState.Thinking} size={96} walkRangePx={40} />);
      expect(screen.getByRole("img")).toHaveAttribute("data-reduced-motion", "false");
      act(() => {
        for (const cb of listeners) {
          cb({ matches: true } as MediaQueryListEvent);
        }
      });
      expect(screen.getByRole("img")).toHaveAttribute("data-reduced-motion", "true");
      expect(screen.getByRole("img").closest("[data-companion-state]")).toHaveAttribute(
        "data-reduced-motion",
        "true",
      );
    } finally {
      window.matchMedia = originalMatchMedia;
    }
  });

  it("generates unique SVG gradient IDs across multiple mounted instances", () => {
    const { container } = render(
      <div>
        <CompanionPortrait state={CompanionState.Idle} size={64} />
        <CompanionPortrait state={CompanionState.Speaking} size={96} rms={0.4} />
      </div>,
    );
    const grads = Array.from(container.querySelectorAll("radialGradient"));
    expect(grads).toHaveLength(2);
    expect(grads[0].id).toBeTruthy();
    expect(grads[1].id).toBeTruthy();
    expect(grads[0].id).not.toBe(grads[1].id);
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
