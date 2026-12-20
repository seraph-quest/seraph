import { render, screen } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { describe, expect, it } from "vitest";
import { Card } from "./Card";

describe("Card", () => {
  it("is a plain div with no heading by default", () => {
    const { container } = render(<Card>Body</Card>);
    const card = container.firstElementChild!;
    expect(card.tagName).toBe("DIV");
    expect(card).toHaveClass("ui-card");
    expect(screen.queryByRole("heading")).not.toBeInTheDocument();
  });

  it("draws a named article with its title as a heading", () => {
    render(<Card as="article" aria-label="Pending approvals" title="Pending approvals"><p>None</p></Card>);
    const card = screen.getByRole("article", { name: "Pending approvals" });
    expect(screen.getByRole("heading", { level: 3, name: "Pending approvals" })).toBeInTheDocument();
    expect(card).toHaveTextContent("None");
  });

  it("draws a named section as a region, with the heading level asked for and actions beside it", () => {
    render(<Card as="section" aria-label="Desktop" title="Desktop" titleLevel={2} compact actions={<button type="button">Set up</button>} />);
    const region = screen.getByRole("region", { name: "Desktop" });
    expect(region).toHaveClass("ui-card", "ui-card--compact");
    expect(screen.getByRole("heading", { level: 2, name: "Desktop" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Set up" })).toBeInTheDocument();
  });

  it("passes test hooks and extra classes through", () => {
    render(<Card data-testid="home-card" className="cockpit-home-card">x</Card>);
    expect(screen.getByTestId("home-card")).toHaveClass("ui-card", "cockpit-home-card");
  });
});
