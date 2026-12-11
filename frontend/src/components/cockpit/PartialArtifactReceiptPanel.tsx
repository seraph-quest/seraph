// Authenticated partial artifact receipt of the cockpit inspector (#1516):
// split out of CockpitView. Behaviour and DOM are unchanged. The presentation
// ref stays owned by CockpitView so its exact-receipt effect can read it.
import { type Ref } from "react";
import { partialInspectionKey, type PartialArtifactInspectionBinding } from "./partialArtifactInspection";

export interface PartialArtifactReceiptPanelProps {
  binding: PartialArtifactInspectionBinding;
  artifactId: string;
  sizeBytes?: number | null;
  contentSha256?: string | null;
  runId?: string | null;
  receiptRef: Ref<HTMLDivElement>;
}

export function PartialArtifactReceiptPanel({
  binding,
  artifactId,
  sizeBytes,
  contentSha256,
  runId,
  receiptRef,
}: PartialArtifactReceiptPanelProps) {
  return (
    <div ref={receiptRef}
      data-partial-receipt={partialInspectionKey(binding)}
      aria-label="Authenticated partial artifact receipt">
      <p>Artifact receipt {artifactId} · {sizeBytes} bytes · SHA-256 {contentSha256}</p>
      <p>Owner {binding.ownerSessionId} · child {runId} · delegation {binding.output.delegation_invocation_id}</p>
      <p>Metadata only. File content is not previewed; the server physically verifies it when accepting the partial decision.</p>
    </div>
  );
}