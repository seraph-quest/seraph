import { fireEvent, render, screen } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { describe, expect, it, vi } from "vitest";
import { LoadState } from "./LoadState";

describe("LoadState", () => {
  it("shows a quiet loading line as a status, and not the content", () => {
    render(<LoadState state="loading" loading="Loading reports…"><p>Ready content</p></LoadState>);
    expect(screen.getByRole("status")).toHaveTextContent("Loading reports…");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByText("Ready content")).not.toBeInTheDocument();
  });

  it("uses a default loading line", () => {
    render(<LoadState state="loading" />);
    expect(screen.getByRole("status")).toHaveTextContent("Loading…");
  });

  it("draws what it is given when empty, or a plain default", () => {
    const { rerender } = render(<LoadState state="empty" empty={<p>No reports yet.</p>}><p>Ready content</p></LoadState>);
    expect(screen.getByText("No reports yet.")).toBeInTheDocument();
    expect(screen.queryByText("Ready content")).not.toBeInTheDocument();
    rerender(<LoadState state="empty" />);
    expect(screen.getByText("Nothing here yet.")).toBeInTheDocument();
  });

  it("says what failed and offers Try again", () => {
    const onRetry = vi.fn();
    render(<LoadState state="error" error="Reports didn't load." onRetry={onRetry} />);
    // An error is announced at once; loading is only a polite status.
    expect(screen.getByRole("alert")).toHaveTextContent("Reports didn't load.");
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(onRetry).toHaveBeenCalledTimes(1);
  });

  it("holds Try again while disabled and names it as asked", () => {
    const onRetry = vi.fn();
    render(<LoadState state="error" onRetry={onRetry} retryLabel="Check again" retryDisabled />);
    const retry = screen.getByRole("button", { name: "Check again" });
    expect(retry).toBeDisabled();
    fireEvent.click(retry);
    expect(onRetry).not.toHaveBeenCalled();
  });

  it("offers no button when there is nothing to retry", () => {
    render(<LoadState state="error" error="Unavailable." />);
    expect(screen.getByRole("alert")).toHaveTextContent("Unavailable.");
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });

  it("draws only the content when ready", () => {
    render(<LoadState state="ready"><p>Ready content</p></LoadState>);
    expect(screen.getByText("Ready content")).toBeInTheDocument();
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});
