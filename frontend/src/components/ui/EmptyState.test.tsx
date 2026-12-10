import { fireEvent, render, screen, within } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { describe, expect, it, vi } from "vitest";
import { Button } from "./Button";
import { EmptyState } from "./EmptyState";

describe("EmptyState", () => {
  it("says what is not here, what will appear, and offers one action", () => {
    const onAction = vi.fn();
    render(
      <EmptyState as="article" aria-label="Nothing waiting" title="Nothing is waiting" action={<Button variant="primary" onClick={onAction}>Get your first result</Button>} hint="Or ask Seraph.">
        <p>Next steps appear here as Seraph works.</p>
      </EmptyState>,
    );
    const empty = screen.getByRole("article", { name: "Nothing waiting" });
    expect(within(empty).getByRole("heading", { level: 3, name: "Nothing is waiting" })).toBeInTheDocument();
    expect(empty).toHaveTextContent("Next steps appear here as Seraph works.");
    expect(empty).toHaveTextContent("Or ask Seraph.");
    const buttons = within(empty).getAllByRole("button");
    expect(buttons).toHaveLength(1);
    fireEvent.click(buttons[0]);
    expect(onAction).toHaveBeenCalledTimes(1);
  });

  it("draws only a title when that is all it has", () => {
    const { container } = render(<EmptyState title="No reports yet" titleLevel={4} />);
    expect(screen.getByRole("heading", { level: 4, name: "No reports yet" })).toBeInTheDocument();
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
    expect(container.querySelector(".ui-empty-body")).toBeNull();
  });
});
