import { createRef } from "react";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { PartialArtifactReceiptPanel } from "./PartialArtifactReceiptPanel";
import { partialInspectionKey, type PartialArtifactInspectionBinding } from "./partialArtifactInspection";

function binding(overrides: Partial<PartialArtifactInspectionBinding> = {}): PartialArtifactInspectionBinding {
  return {
    ownerPrincipalId: "principal-1",
    ownerSessionId: "session-1",
    taskId: "task-1",
    taskRevision: 2,
    attemptId: "attempt-1",
    workflowRunId: "run-1",
    planRevision: 3,
    manifestRevision: 4,
    output: {
      child_task_id: "child-task-1",
      child_job_id: "child-job-1",
      delegation_invocation_id: "delegation-1",
      artifact_id: "artifact-1",
      content_sha256: "a".repeat(64),
      size_bytes: 2048,
    },
    ...overrides,
  };
}

describe("PartialArtifactReceiptPanel", () => {
  it("renders the authenticated receipt metadata lines", () => {
    render(<PartialArtifactReceiptPanel
      binding={binding()}
      artifactId="artifact-9"
      sizeBytes={4096}
      contentSha256={"b".repeat(64)}
      runId="run-7"
      receiptRef={createRef<HTMLDivElement>()}
    />);

    expect(screen.getByLabelText("Authenticated partial artifact receipt")).toBeInTheDocument();
    expect(screen.getByText(`Artifact receipt artifact-9 · 4096 bytes · SHA-256 ${"b".repeat(64)}`)).toBeInTheDocument();
    expect(screen.getByText("Owner session-1 · child run-7 · delegation delegation-1")).toBeInTheDocument();
    expect(screen.getByText("Metadata only. File content is not previewed; the server physically verifies it when accepting the partial decision.")).toBeInTheDocument();
  });

  it("exposes the inspection key on the presentation ref for the exact-receipt check", () => {
    const receiptRef = createRef<HTMLDivElement>();
    const theBinding = binding();
    render(<PartialArtifactReceiptPanel
      binding={theBinding}
      artifactId="artifact-9"
      sizeBytes={4096}
      contentSha256={"b".repeat(64)}
      runId="run-7"
      receiptRef={receiptRef}
    />);

    expect(receiptRef.current).not.toBeNull();
    expect(receiptRef.current?.dataset.partialReceipt).toBe(partialInspectionKey(theBinding));
  });

  it("renders missing optional artifact fields without values", () => {
    render(<PartialArtifactReceiptPanel
      binding={binding()}
      artifactId="artifact-9"
      receiptRef={createRef<HTMLDivElement>()}
    />);

    // Empty interpolations leave the surrounding separators; the text matcher
    // compares normalized text, so expect the collapsed form.
    expect(screen.getByText("Artifact receipt artifact-9 · bytes · SHA-256")).toBeInTheDocument();
    expect(screen.getByText("Owner session-1 · child · delegation delegation-1")).toBeInTheDocument();
  });

  it("renders delegation identifiers as escaped plaintext", () => {
    const hostile = "<img src=x onerror=alert(1)>";
    render(<PartialArtifactReceiptPanel
      binding={binding({ output: { ...binding().output, delegation_invocation_id: hostile } })}
      artifactId="artifact-9"
      sizeBytes={1}
      contentSha256={"a".repeat(64)}
      runId="run-1"
      receiptRef={createRef<HTMLDivElement>()}
    />);

    expect(screen.getByText(`Owner session-1 · child run-1 · delegation ${hostile}`)).toBeInTheDocument();
    expect(document.querySelectorAll("img")).toHaveLength(0);
  });
});