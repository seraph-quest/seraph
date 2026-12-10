import { createRef, useState } from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { describe, expect, it, vi } from "vitest";
import { Fold } from "./Fold";

function details(summaryText: string) {
  return screen.getByText(summaryText).closest("details") as HTMLDetailsElement;
}

describe("Fold", () => {
  it("starts closed, keeps its content in the page, and opens and closes from its summary", () => {
    render(<Fold summary="Details"><p>Source · 2026-10-09</p></Fold>);
    const fold = details("Details");
    expect(fold.open).toBe(false);
    expect(screen.getByText("Source · 2026-10-09")).toBeInTheDocument();
    fireEvent.click(screen.getByText("Details"));
    expect(fold.open).toBe(true);
    fireEvent.click(screen.getByText("Details"));
    expect(fold.open).toBe(false);
  });

  it("opens by default when asked", () => {
    render(<Fold summary="More" defaultOpen>x</Fold>);
    expect(details("More").open).toBe(true);
  });

  it("follows a controlled open state and reports requests", () => {
    const onOpenChange = vi.fn();
    const { rerender } = render(<Fold summary="Details" open={false} onOpenChange={onOpenChange}>x</Fold>);
    fireEvent.click(screen.getByText("Details"));
    expect(onOpenChange).toHaveBeenCalledWith(true);
    // Nothing changes until the owner says so.
    expect(details("Details").open).toBe(false);
    rerender(<Fold summary="Details" open onOpenChange={onOpenChange}>x</Fold>);
    expect(details("Details").open).toBe(true);
  });

  it("works as a controlled fold in a parent", () => {
    function Parent() {
      const [open, setOpen] = useState(false);
      return <><Fold summary="Details" open={open} onOpenChange={setOpen}>inside</Fold><span>{open ? "is open" : "is closed"}</span></>;
    }
    render(<Parent />);
    fireEvent.click(screen.getByText("Details"));
    expect(screen.getByText("is open")).toBeInTheDocument();
    expect(details("Details").open).toBe(true);
  });

  it("mounts lazy content on first open and keeps it after closing", () => {
    render(<Fold summary="Audit log" lazy><p>Log rows</p></Fold>);
    expect(screen.queryByText("Log rows")).not.toBeInTheDocument();
    fireEvent.click(screen.getByText("Audit log"));
    expect(screen.getByText("Log rows")).toBeInTheDocument();
    fireEvent.click(screen.getByText("Audit log"));
    expect(screen.getByText("Log rows")).toBeInTheDocument();
  });

  it("names its summary for assistive technology and passes a ref, id and test hooks", () => {
    const ref = createRef<HTMLElement>();
    render(<Fold summary="Details" summaryLabel="Desktop details" summaryRef={ref} id="settings-desktop" data-testid="desktop-details" framed>x</Fold>);
    const summary = screen.getByLabelText("Desktop details");
    expect(summary.tagName).toBe("SUMMARY");
    expect(ref.current).toBe(summary);
    const fold = screen.getByTestId("desktop-details");
    expect(fold).toHaveAttribute("id", "settings-desktop");
    expect(fold).toHaveClass("ui-fold", "ui-fold--framed");
  });
});
