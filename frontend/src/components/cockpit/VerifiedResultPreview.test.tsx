import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { VerifiedResultPreview, type VerifiedResultPreviewProps } from "./VerifiedResultPreview";
import type { BoardBrowserResultPreview, BoardCalendarResultPreview } from "./boardBoundResults";

function browserResult(overrides: Partial<BoardBrowserResultPreview> = {}): BoardBrowserResultPreview {
  return {
    schema_version: 1,
    capability_id: "browser.public-task.v1",
    artifact_id: "artifact-1",
    readback_id: "readback-1",
    content_sha256: "a".repeat(64),
    file_path: "evidence/browser-result.json",
    extracts: [
      { action_index: 0, kind: "extract", attribute: null, selector_digest: "b".repeat(64), value: "Page title text" },
    ],
    checks: [
      { action_index: 0, kind: "content_sha256", selector_digest: null, expected_digest: "a".repeat(64), actual_digest: "a".repeat(64), passed: true },
    ],
    request_count: 3,
    ...overrides,
  };
}

function calendarResult(overrides: Partial<BoardCalendarResultPreview> = {}): BoardCalendarResultPreview {
  return {
    schema_version: 1,
    capability_id: "calendar.meeting-prep.v1",
    artifact_id: "artifact-2",
    readback_id: "readback-2",
    file_path: "evidence/calendar-result.json",
    content_sha256: "c".repeat(64),
    event_key: "event-key-1",
    event_revision: "rev-2",
    summary: "Prepared the weekly planning meeting.",
    agenda: ["Review the board", "Close the sprint"],
    questions: ["Who owns the follow-up?"],
    risks: ["Attendee overlap"],
    preparation_steps: ["Send the agenda"],
    ...overrides,
  };
}

function previewProps(overrides: Partial<VerifiedResultPreviewProps> = {}): VerifiedResultPreviewProps {
  return {
    browserResult: null,
    browserResultRequested: false,
    calendarResult: null,
    calendarResultRequested: false,
    ownerPrincipalId: "principal",
    ownerSessionId: "session",
    ...overrides,
  };
}

describe("VerifiedResultPreview", () => {
  it("renders nothing until a result is requested", () => {
    render(<VerifiedResultPreview {...previewProps()} />);
    expect(screen.queryByLabelText("Verified browser result preview")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Verified calendar preparation result")).not.toBeInTheDocument();
  });

  it("renders the verified browser result with extracts and checks", () => {
    render(<VerifiedResultPreview {...previewProps({
      browserResult: browserResult(),
      browserResultRequested: true,
    })} />);

    expect(screen.getByLabelText("Verified browser result preview")).toBeInTheDocument();
    expect(screen.getByText("verified extraction readback")).toBeInTheDocument();
    expect(screen.getByText("requests 3")).toBeInTheDocument();
    expect(screen.getByText("extract 1 · action 1 · page text")).toBeInTheDocument();
    expect(screen.getByText("Page title text")).toBeInTheDocument();
    expect(screen.getByText(/check 1 · content_sha256 · passed/)).toBeInTheDocument();
  });

  it("renders browser extraction text as escaped plaintext", () => {
    const scriptText = "<script>alert('browser')</script>";
    render(<VerifiedResultPreview {...previewProps({
      browserResult: browserResult({
        extracts: [{ action_index: 0, kind: "extract", attribute: "text", selector_digest: "b".repeat(64), value: scriptText }],
      }),
      browserResultRequested: true,
    })} />);

    expect(screen.getByText(scriptText, { selector: "pre", exact: true })).toBeInTheDocument();
    expect(document.querySelectorAll("script")).toHaveLength(0);
  });

  it("shows the unavailable status when the browser result is requested but missing", () => {
    render(<VerifiedResultPreview {...previewProps({ browserResultRequested: true })} />);
    expect(screen.getByText("Browser result preview unavailable; verified artifact metadata remains available. Refresh task evidence and retry.")).toBeInTheDocument();
  });

  it("shows empty extract and check states for a result without them", () => {
    render(<VerifiedResultPreview {...previewProps({
      browserResult: browserResult({ extracts: [], checks: [], request_count: 0 }),
      browserResultRequested: true,
    })} />);
    expect(screen.getByText("No extracted values.")).toBeInTheDocument();
    expect(screen.getByText("No checks recorded.")).toBeInTheDocument();
    expect(screen.getByText("requests 0")).toBeInTheDocument();
  });

  it("renders the verified calendar preparation result with its sections", () => {
    render(<VerifiedResultPreview {...previewProps({
      calendarResult: calendarResult(),
      calendarResultRequested: true,
    })} />);

    expect(screen.getByLabelText("Verified calendar preparation result")).toBeInTheDocument();
    expect(screen.getByText("verified preparation readback")).toBeInTheDocument();
    expect(screen.getByText("event binding event-key-1 · revision rev-2")).toBeInTheDocument();
    expect(screen.getByText("Prepared the weekly planning meeting.")).toBeInTheDocument();
    expect(screen.getByText("agenda")).toBeInTheDocument();
    expect(screen.getByText("Review the board")).toBeInTheDocument();
    expect(screen.getByText("Close the sprint")).toBeInTheDocument();
    expect(screen.getByText("Who owns the follow-up?")).toBeInTheDocument();
    expect(screen.getByText("Attendee overlap")).toBeInTheDocument();
    expect(screen.getByText("Send the agenda")).toBeInTheDocument();
  });

  it("reports empty calendar fields as None recorded", () => {
    render(<VerifiedResultPreview {...previewProps({
      calendarResult: calendarResult({ agenda: [], questions: [], risks: [], preparation_steps: [] }),
      calendarResultRequested: true,
    })} />);
    expect(screen.getAllByText("None recorded.")).toHaveLength(4);
  });

  it("shows the unavailable status when the calendar result is requested but missing", () => {
    render(<VerifiedResultPreview {...previewProps({ calendarResultRequested: true })} />);
    expect(screen.getByText("Calendar preparation preview unavailable; verified artifact metadata remains available. Refresh task evidence and retry.")).toBeInTheDocument();
  });

  it("renders related sources with the operator owner identifiers", () => {
    render(<VerifiedResultPreview {...previewProps({
      calendarResult: calendarResult({
        related_sources: {
          classification: "local_related_context_not_model_input",
          memory_status: "no_learning",
          sources: [],
        },
      }),
      calendarResultRequested: true,
    })} />);
    expect(screen.getByLabelText("Verified calendar preparation result")).toBeInTheDocument();
    expect(screen.getByLabelText("Task local related references")).toBeInTheDocument();
    expect(screen.getByText(/local_related_context_not_model_input · no_learning/)).toBeInTheDocument();
  });
});