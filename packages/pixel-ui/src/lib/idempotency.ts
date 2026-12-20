/** Generate a deterministic-format idempotency key accepted by all WorkBoard endpoints (alnum/colon/hyphen). */
export function makeAlnumIdempotencyKey(prefix: string): string {
  const rand = typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
    ? crypto.randomUUID()
    : `${Date.now()}-${Math.floor(Math.random() * 1e9)}`;
  return `${prefix}-${rand}`.replace(/[^a-zA-Z0-9:-]/g, "-").slice(0, 96);
}
