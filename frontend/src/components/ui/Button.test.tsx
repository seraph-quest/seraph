import { createRef } from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { describe, expect, it, vi } from "vitest";
import { Button, buttonClassName } from "./Button";

describe("Button", () => {
  it("is a plain button named by its words, secondary and type=button by default", () => {
    const onClick = vi.fn();
    render(<Button onClick={onClick}>Save</Button>);
    const button = screen.getByRole("button", { name: "Save" });
    expect(button).toHaveAttribute("type", "button");
    expect(button).toHaveClass("ui-button", "ui-button--secondary");
    expect(button).not.toHaveClass("ui-button--compact");
    fireEvent.click(button);
    expect(onClick).toHaveBeenCalledTimes(1);
  });

  it.each(["primary", "secondary", "quiet", "danger"] as const)("draws the %s variant", (variant) => {
    render(<Button variant={variant}>Go</Button>);
    expect(screen.getByRole("button", { name: "Go" })).toHaveClass("ui-button", `ui-button--${variant}`);
  });

  it("does not act while disabled", () => {
    const onClick = vi.fn();
    render(<Button disabled onClick={onClick}>Send</Button>);
    const button = screen.getByRole("button", { name: "Send" });
    expect(button).toBeDisabled();
    fireEvent.click(button);
    expect(onClick).not.toHaveBeenCalled();
  });

  it("submits its form only when asked to", () => {
    const onSubmit = vi.fn((event: { preventDefault: () => void }) => event.preventDefault());
    render(<form onSubmit={onSubmit}><Button>Other</Button><Button type="submit" variant="primary">Send</Button></form>);
    fireEvent.click(screen.getByRole("button", { name: "Other" }));
    expect(onSubmit).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(onSubmit).toHaveBeenCalledTimes(1);
  });

  it("takes an accessible name for an icon-only button and keeps extra classes", () => {
    render(<Button iconOnly size="compact" variant="quiet" aria-label="Collapse conversation" className="extra"><span aria-hidden="true">→</span></Button>);
    const button = screen.getByRole("button", { name: "Collapse conversation" });
    expect(button).toHaveClass("ui-button--icon", "ui-button--compact", "ui-button--quiet", "extra");
  });

  it("passes a ref to the button element", () => {
    const ref = createRef<HTMLButtonElement>();
    render(<Button ref={ref}>Focus me</Button>);
    expect(ref.current).toBe(screen.getByRole("button", { name: "Focus me" }));
  });

  it("gives the same classes to a button another component draws", () => {
    expect(buttonClassName()).toBe("ui-button ui-button--secondary");
    expect(buttonClassName({ variant: "quiet", size: "compact", className: "x" })).toBe("ui-button ui-button--quiet ui-button--compact x");
  });
});
