import { render, screen } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { describe, expect, it } from "vitest";
import { Pill, ToneDot } from "./Pill";

describe("Pill", () => {
  it.each(["good", "info", "warn", "bad", "off"] as const)("always shows its word for the %s tone", (tone) => {
    const { container } = render(<Pill tone={tone}>Ready</Pill>);
    const pill = screen.getByText("Ready");
    expect(pill).toHaveClass("ui-pill", `ui-pill--${tone}`);
    expect(pill).toHaveAttribute("data-tone", tone);
    // The dot is decorative; the word carries the state.
    expect(container.querySelector(".ui-dot")).toHaveAttribute("aria-hidden", "true");
    expect(pill).toHaveTextContent(/^Ready$/);
  });

  it("passes a title and other attributes through", () => {
    render(<Pill tone="warn" title="Waiting for you">Needs you</Pill>);
    expect(screen.getByTitle("Waiting for you")).toHaveTextContent("Needs you");
  });
});

describe("ToneDot", () => {
  it("is hidden from assistive technology and carries its tone", () => {
    const { container } = render(<ToneDot tone="bad" />);
    const dot = container.querySelector("[data-tone]");
    expect(dot).toHaveAttribute("data-tone", "bad");
    expect(dot).toHaveAttribute("aria-hidden", "true");
    expect(dot).toHaveClass("ui-dot", "ui-dot--bad");
  });
});
