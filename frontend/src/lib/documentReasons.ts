// Plain operator text for typed document refusals (#1350). The backend sends the
// same sentence as `message`; this keeps retained states readable too.
export const DOCUMENT_MEMORY_LIMIT_UNSUPPORTED = "document_memory_limit_unsupported";

export type DocumentAction = "read" | "compare" | "build";

export function documentReasonText(code: unknown, action: DocumentAction): string | null {
  if (code !== DOCUMENT_MEMORY_LIMIT_UNSUPPORTED) return null;
  return `Seraph can't ${action} documents on this computer. It needs a memory limit that this operating system can't set. This works on Linux.`;
}
