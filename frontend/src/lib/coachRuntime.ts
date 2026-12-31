/** Runtime-status helpers for surfaces that depend on the optional Coach bundle. */

export function isCoachActive(runtime: unknown): boolean {
  const status = runtime as { seams?: unknown };
  return Array.isArray(status?.seams) && status.seams.some((value: unknown) => {
    if (!value || typeof value !== "object") return false;
    const seam = value as Record<string, unknown>;
    return seam.domain === "seraph.coach.v1" && seam.state === "active"
      && (seam.owner_kind === "cordis" || seam.owner_kind === "native");
  });
}