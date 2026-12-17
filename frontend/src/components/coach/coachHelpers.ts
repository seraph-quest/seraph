const REFLECTION_DELAY_MS = 24 * 60 * 60 * 1000;

export const NEAR_ATTESTATION_REQUIRED = "coach_near_attestation_required";
export const NEAR_ATTESTATION_COPY = "The sealed model needs verification before Coach can send messages.";

/** Compute the default 24-hour reflection due timestamp for a logged pain entry. */
export const painReflectionDue = (): number => Date.now() + REFLECTION_DELAY_MS;

export interface ReadCoachMessage {
  id?: string;
  role: string;
  text: string;
  records: string[];
}

/** Parse serialized Coach thread messages into displayable turns and referenced record IDs. */
export function readCoachMessages(raw: string): ReadCoachMessage[] {
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.flatMap((message: unknown) => {
      if (!message || typeof message !== "object") return [];
      const value = message as {
        id?: string;
        role?: string;
        content?: string;
        parts?: Array<{ type?: string; text?: string; record_id?: unknown; output?: unknown }>;
      };
      if (value.role !== "user" && value.role !== "assistant") return [];
      const parts = Array.isArray(value.parts) ? value.parts : [];
      const text = typeof value.content === "string"
        ? value.content
        : parts.flatMap((part) => (part?.type === "text" && typeof part.text === "string" ? [part.text] : [])).join("\n");
      const records = parts.flatMap((part) => {
        if (part?.type === "coach-record" && typeof part.record_id === "string" && part.record_id.length <= 128) {
          return [part.record_id];
        }
        if (!part?.type?.startsWith("tool-") || !part.output || typeof part.output !== "object") return [];
        const output = part.output as { recordId?: unknown; record?: { id?: unknown } };
        const id = output.recordId ?? output.record?.id;
        return typeof id === "string" && id.length <= 128 ? [id] : [];
      });
      return text || records.length
        ? [{ id: typeof value.id === "string" ? value.id : undefined, role: value.role, text, records }]
        : [];
    });
  } catch {
    return [];
  }
}
