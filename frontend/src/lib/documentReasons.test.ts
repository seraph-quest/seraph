import { expect, it } from "vitest";
import { DOCUMENT_MEMORY_LIMIT_UNSUPPORTED, documentReasonText } from "./documentReasons";

it("turns only the typed memory-limit refusal into plain text (#1350)", () => {
  expect(documentReasonText(DOCUMENT_MEMORY_LIMIT_UNSUPPORTED, "read")).toBe(
    "Seraph can't read documents on this computer. It needs a memory limit that this operating system can't set. This works on Linux.");
  expect(documentReasonText(DOCUMENT_MEMORY_LIMIT_UNSUPPORTED, "compare")).toMatch(/^Seraph can't compare documents/);
  expect(documentReasonText("document_parser_failed", "read")).toBeNull();
  expect(documentReasonText(null, "read")).toBeNull();
});
