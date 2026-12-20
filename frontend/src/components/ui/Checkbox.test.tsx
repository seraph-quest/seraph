import { render, screen } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { describe, expect, it } from "vitest";
import { Checkbox } from "./Checkbox";

describe("Checkbox", () => {
  it("is a native checkbox with the kit class, named by its aria-label", () => {
    render(<Checkbox aria-label="Done: Ship it" checked={false} onChange={() => undefined} className="extra" />);
    const box = screen.getByRole("checkbox", { name: "Done: Ship it" });
    expect(box).toHaveAttribute("type", "checkbox");
    expect(box).toHaveClass("ui-check", "extra");
    expect(box).not.toBeChecked();
  });

  it("reports its checked and disabled state", () => {
    render(<Checkbox aria-label="Done" checked disabled onChange={() => undefined} />);
    const box = screen.getByRole("checkbox", { name: "Done" });
    expect(box).toBeChecked();
    expect(box).toBeDisabled();
  });
});
