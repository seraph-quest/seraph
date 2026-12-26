import { useCallback, useEffect, useRef, useState } from "react";
import {
  BadgeTone,
  ButtonVariant,
  FrameVariant,
  GovernedScheduleState,
  OwnershipAccess,
  PixelIconName,
  RoutineLifecycleState,
  SourceWatchState,
  type SettingsSection,
  type GovernedScheduleBindingItem,
  type GuardianRoutineItem,
  type SourceWatchItem,
} from "../types";
import { humanizeError } from "../lib/humanErrors";
import { isMobilePairingActive, type SeraphHostBridge } from "../runtime/hostBridge";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon } from "./primitives";
import { ResearchRoutinesPanel } from "./ResearchRoutinesPanel";

export interface RoutinesTabProps {
  bridge: SeraphHostBridge;
  onOpenSettings?: (section: SettingsSection, focusTarget?: string) => void;
}

function makeIdempotencyKey(prefix: string): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return `${prefix}-${crypto.randomUUID()}`;
  }
  return `${prefix}-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

async function readApiError(resp: Response, fallback: string): Promise<string> {
  let detail = "";
  try {
    const body = (await resp.json()) as { detail?: unknown; message?: unknown };
    if (typeof body.detail === "string" && body.detail.trim()) {
      detail = body.detail.trim();
    } else if (body.detail && typeof body.detail === "object") {
      const obj = body.detail as { code?: unknown; message?: unknown };
      const msg = typeof obj.message === "string" ? obj.message.trim() : "";
      const code = typeof obj.code === "string" ? obj.code.trim() : "";
      if (msg && code) detail = `${msg} (${code})`;
      else if (msg) detail = msg;
      else if (code) detail = `${fallback} (${code})`;
    } else if (typeof body.message === "string" && body.message.trim()) {
      detail = body.message.trim();
    }
  } catch {
    // Ignore non-JSON error bodies.
  }
  return humanizeError(detail || fallback, resp.status).summary;
}

function stateBadgeTone(state?: string): BadgeTone {
  switch (state) {
    case RoutineLifecycleState.Active:
      return BadgeTone.Ready;
    case RoutineLifecycleState.Paused:
    case RoutineLifecycleState.Prepared:
    case RoutineLifecycleState.Draft:
      return BadgeTone.NeedsYou;
    case SourceWatchState.Blocked:
      return BadgeTone.Blocked;
    case RoutineLifecycleState.Revoked:
    case GovernedScheduleState.Expired:
    default:
      return BadgeTone.Off;
  }
}

function formatCadence(cadence: GovernedScheduleBindingItem["cadence"]): string {
  const kind = cadence.kind || "scheduled";
  const tz = cadence.timezone || "UTC";
  if (typeof cadence.daily_hour === "number" && typeof cadence.daily_minute === "number") {
    const hh = String(cadence.daily_hour).padStart(2, "0");
    const mm = String(cadence.daily_minute).padStart(2, "0");
    return `${kind} · ${hh}:${mm} ${tz}`;
  }
  return `${kind} · ${tz}`;
}

function nonSuccessOutcomeMessage(payload: unknown, fallback: string): string | null {
  if (!payload || typeof payload !== "object") return null;
  const obj = payload as {
    status?: unknown;
    reason_code?: unknown;
    cancellation?: { status?: unknown; reason_code?: unknown; operator_action?: unknown } | null;
  };
  if (obj.status === "blocked" || obj.status === "deferred") {
    const reason = typeof obj.reason_code === "string" && obj.reason_code.trim()
      ? ` (${obj.reason_code.trim()})`
      : "";
    return `${fallback}: ${obj.status}${reason}.`;
  }
  if (obj.cancellation && typeof obj.cancellation === "object" && obj.cancellation.status === "blocked") {
    const reason = typeof obj.cancellation.reason_code === "string" && obj.cancellation.reason_code.trim()
      ? ` (${obj.cancellation.reason_code.trim()})`
      : "";
    return `${fallback}: active job cancellation blocked${reason}.`;
  }
  return null;
}

export function RoutinesTab({ bridge, onOpenSettings }: RoutinesTabProps) {
  const [mobileLocked, setMobileLocked] = useState<boolean | null>(null);
  const [loading, setLoading] = useState(false);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const [routines, setRoutines] = useState<GuardianRoutineItem[]>([]);
  const [routinesError, setRoutinesError] = useState<string | null>(null);

  const [watches, setWatches] = useState<SourceWatchItem[]>([]);
  const [watchesError, setWatchesError] = useState<string | null>(null);

  const [schedules, setSchedules] = useState<GovernedScheduleBindingItem[]>([]);
  const [schedulesError, setSchedulesError] = useState<string | null>(null);

  const loadSeqRef = useRef(0);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      loadSeqRef.current += 1;
    };
  }, []);

  const loadAll = useCallback(async (preserveError?: "routines" | "watches" | "schedules") => {
    const seq = ++loadSeqRef.current;
    const isCurrent = () => mountedRef.current && seq === loadSeqRef.current;
    setLoading(true);
    try {
      const paired = await isMobilePairingActive(bridge);
      if (!isCurrent()) return;
      setMobileLocked(paired);
      if (paired) {
        setRoutines([]);
        setWatches([]);
        setSchedules([]);
        setRoutinesError(null);
        setWatchesError(null);
        setSchedulesError(null);
        setNotice(null);
        return;
      }

      const [rtRes, swRes, gsRes] = await Promise.allSettled([
        bridge.apiFetch("/api/capabilities/routines", { cache: "no-store" }),
        bridge.apiFetch("/api/capabilities/source-watches", { cache: "no-store" }),
        bridge.apiFetch("/api/governed-schedules", { cache: "no-store" }),
      ]);
      if (!isCurrent()) return;

      // Guardian Routines
      if (rtRes.status === "fulfilled") {
        if (rtRes.value.ok) {
          try {
            const raw: unknown = await rtRes.value.json();
            if (!raw || typeof raw !== "object") {
              throw new Error("Unexpected routines response shape");
            }
            const data = raw as { routines?: GuardianRoutineItem[] };
            if (isCurrent()) {
              setRoutines(Array.isArray(data.routines) ? data.routines : []);
              if (preserveError !== "routines") setRoutinesError(null);
            }
          } catch (err) {
            if (isCurrent()) {
              setRoutines([]);
              setRoutinesError(humanizeError(err instanceof Error ? err.message : "Failed to parse routines").summary);
            }
          }
        } else {
          const msg = await readApiError(rtRes.value, "Failed to load routines");
          if (isCurrent()) {
            setRoutines([]);
            setRoutinesError(msg);
          }
        }
      } else if (isCurrent()) {
        setRoutines([]);
        setRoutinesError(humanizeError(String(rtRes.reason)).summary);
      }

      // Source Watches (backend returns a bare array)
      if (swRes.status === "fulfilled") {
        if (swRes.value.ok) {
          try {
            const raw: unknown = await swRes.value.json();
            if (!Array.isArray(raw)) {
              throw new Error("Unexpected source watches response shape");
            }
            if (isCurrent()) {
              setWatches(raw as SourceWatchItem[]);
              if (preserveError !== "watches") setWatchesError(null);
            }
          } catch (err) {
            if (isCurrent()) {
              setWatches([]);
              setWatchesError(humanizeError(err instanceof Error ? err.message : "Failed to parse source watches").summary);
            }
          }
        } else {
          const msg = await readApiError(swRes.value, "Failed to load source watches");
          if (isCurrent()) {
            setWatches([]);
            setWatchesError(msg);
          }
        }
      } else if (isCurrent()) {
        setWatches([]);
        setWatchesError(humanizeError(String(swRes.reason)).summary);
      }

      // Governed Schedules
      if (gsRes.status === "fulfilled") {
        if (gsRes.value.ok) {
          try {
            const raw: unknown = await gsRes.value.json();
            if (!raw || typeof raw !== "object") {
              throw new Error("Unexpected governed schedules response shape");
            }
            const data = raw as { bindings?: GovernedScheduleBindingItem[] };
            if (isCurrent()) {
              setSchedules(Array.isArray(data.bindings) ? data.bindings : []);
              if (preserveError !== "schedules") setSchedulesError(null);
            }
          } catch (err) {
            if (isCurrent()) {
              setSchedules([]);
              setSchedulesError(humanizeError(err instanceof Error ? err.message : "Failed to parse governed schedules").summary);
            }
          }
        } else {
          const msg = await readApiError(gsRes.value, "Failed to load governed schedules");
          if (isCurrent()) {
            setSchedules([]);
            setSchedulesError(msg);
          }
        }
      } else if (isCurrent()) {
        setSchedules([]);
        setSchedulesError(humanizeError(String(gsRes.reason)).summary);
      }
    } finally {
      if (isCurrent()) setLoading(false);
    }
  }, [bridge]);

  useEffect(() => {
    void loadAll();
  }, [loadAll]);

  const runAction = useCallback(
    async (
      key: string,
      section: "routines" | "watches" | "schedules",
      url: string,
      init: RequestInit,
      successText: string,
      errorFallback: string,
      onError: (msg: string | null) => void,
    ) => {
      setBusyKey(key);
      setNotice(null);
      onError(null);
      try {
        const resp = await bridge.apiFetch(url, init);
        if (!mountedRef.current) return;
        if (!resp.ok) {
          onError(await readApiError(resp, errorFallback));
          return;
        }
        let body: unknown = null;
        try {
          body = await resp.json();
        } catch {
          body = null;
        }
        if (!mountedRef.current) return;
        const outcomeError = nonSuccessOutcomeMessage(body, errorFallback);
        if (outcomeError) {
          onError(outcomeError);
          await loadAll(section);
        } else {
          setNotice(successText);
          await loadAll();
        }
      } catch (err) {
        if (mountedRef.current) {
          onError(humanizeError(err instanceof Error ? err.message : String(err)).summary);
        }
      } finally {
        if (mountedRef.current) {
          setBusyKey(null);
        }
      }
    },
    [bridge, loadAll],
  );

  if (mobileLocked === null) {
    return (
      <PixelFrame className="px-card" data-testid="routines-checking-access">
        <div className="px-muted">Checking access…</div>
      </PixelFrame>
    );
  }

  if (mobileLocked) {
    return (
      <PixelFrame className="px-card" data-testid="routines-mobile-lockout">
        <div className="px-muted">
          Routines, source watches, and governed schedules are managed from desktop or web while mobile pairing is active.
        </div>
      </PixelFrame>
    );
  }

  return (
    <div className="px-sidebar-stack" data-testid="routines-tab">
      <div className="px-row-between">
        <h2 className="px-title">Routines, Watches &amp; Schedules</h2>
        <PixelButton
          variant={ButtonVariant.Ghost}
          disabled={loading || busyKey !== null}
          onClick={() => void loadAll()}
        >
          <PixelIcon name={PixelIconName.Refresh} />
          <span>{loading ? "Refreshing…" : "Refresh"}</span>
        </PixelButton>
      </div>

      {notice ? (
        <div className="px-muted" data-testid="routines-notice">{notice}</div>
      ) : null}

      {/* Guardian Routines */}
      <PixelFrame variant={FrameVariant.Gold} className="px-card" data-testid="routines-section-card">
        <div className="px-row-between">
          <h3 className="px-title">Guardian Routines</h3>
          <PixelBadge tone={routines.length > 0 ? BadgeTone.Working : BadgeTone.Off}>
            {routines.length}
          </PixelBadge>
        </div>
        {routinesError ? (
          <div className="px-muted" data-testid="routines-error">{routinesError}</div>
        ) : null}
        {routines.length === 0 ? (
          !routinesError ? <div className="px-muted">No reusable routines saved yet.</div> : null
        ) : (
          <ul className="px-list">
            {routines.map((routine) => {
              const readOnly = routine.ownership_access === OwnershipAccess.RecoveredReadOnly;
              return (
                <li key={routine.id} className="px-list-item" data-testid={`routine-item-${routine.id}`}>
                  <div className="px-row-between">
                    <strong>{routine.name || routine.id}</strong>
                    <div className="px-row-gap">
                      {readOnly ? <PixelBadge tone={BadgeTone.NeedsYou}>Read-only</PixelBadge> : null}
                      <PixelBadge tone={stateBadgeTone(routine.state)}>{routine.state}</PixelBadge>
                      <PixelBadge tone={BadgeTone.Off}>rev {routine.revision}</PixelBadge>
                    </div>
                  </div>
                  <div className="px-muted">
                    Version: {routine.current_version ?? "none"}
                    {routine.package?.status ? ` · Package: ${routine.package.status}` : ""}
                  </div>
                  <div className="px-row-gap">
                    <PixelButton
                      variant={ButtonVariant.Secondary}
                      disabled={
                        readOnly
                        || busyKey !== null
                        || routine.state !== RoutineLifecycleState.Active
                      }
                      onClick={() =>
                        void runAction(
                          `routine:pause:${routine.id}`,
                          "routines",
                          `/api/capabilities/routines/${encodeURIComponent(routine.id)}/pause`,
                          {
                            method: "POST",
                            headers: { "Content-Type": "application/json" },
                            body: JSON.stringify({
                              expected_routine_revision: routine.revision,
                              reason: "Paused from Quest Log",
                            }),
                          },
                          `Paused routine "${routine.name || routine.id}".`,
                          "Failed to pause routine",
                          setRoutinesError,
                        )
                      }
                    >
                      <span>Pause</span>
                    </PixelButton>
                    <PixelButton
                      variant={ButtonVariant.Danger}
                      disabled={
                        readOnly
                        || busyKey !== null
                        || routine.state === RoutineLifecycleState.Revoked
                      }
                      onClick={() =>
                        void runAction(
                          `routine:revoke:${routine.id}`,
                          "routines",
                          `/api/capabilities/routines/${encodeURIComponent(routine.id)}/revoke`,
                          {
                            method: "POST",
                            headers: { "Content-Type": "application/json" },
                            body: JSON.stringify({
                              expected_routine_revision: routine.revision,
                              reason: "Revoked from Quest Log",
                            }),
                          },
                          `Revoked routine "${routine.name || routine.id}".`,
                          "Failed to revoke routine",
                          setRoutinesError,
                        )
                      }
                    >
                      <span>Revoke</span>
                    </PixelButton>
                  </div>
                </li>
              );
            })}
          </ul>
        )}
      </PixelFrame>

      {/* Source Watches */}
      <PixelFrame className="px-card" data-testid="source-watches-section-card">
        <div className="px-row-between">
          <h3 className="px-title">Source Watches</h3>
          <PixelBadge tone={watches.length > 0 ? BadgeTone.Working : BadgeTone.Off}>
            {watches.length}
          </PixelBadge>
        </div>
        {watchesError ? (
          <div className="px-muted" data-testid="source-watches-error">{watchesError}</div>
        ) : null}
        {watches.length === 0 ? (
          !watchesError ? <div className="px-muted">No source watches configured.</div> : null
        ) : (
          <ul className="px-list">
            {watches.map((watch) => {
              const canPauseResume =
                watch.state === SourceWatchState.Active || watch.state === SourceWatchState.Paused;
              const canCancelJob =
                Boolean(watch.active_job_id)
                && typeof watch.active_job_fence === "number"
                && watch.active_job_fence >= 1;
              return (
                <li key={watch.id} className="px-list-item" data-testid={`watch-item-${watch.id}`}>
                  <div className="px-row-between">
                    <strong>{watch.capability_id || watch.id}</strong>
                    <div className="px-row-gap">
                      <PixelBadge tone={stateBadgeTone(watch.state)}>{watch.state}</PixelBadge>
                      <PixelBadge tone={BadgeTone.Off}>plan rev {watch.plan_revision}</PixelBadge>
                    </div>
                  </div>
                  <div className="px-muted">
                    Sources: {Array.isArray(watch.sources) ? watch.sources.length : 0}
                    {` · Mode: ${watch.write_mode}`}
                    {watch.last_status ? ` · Last: ${watch.last_status}` : ""}
                    {watch.last_error_code ? ` (${watch.last_error_code})` : ""}
                  </div>
                  <div className="px-row-gap">
                    <PixelButton
                      variant={ButtonVariant.Primary}
                      disabled={busyKey !== null || watch.state !== SourceWatchState.Active}
                      onClick={() =>
                        void runAction(
                          `watch:run:${watch.id}`,
                          "watches",
                          `/api/capabilities/source-watches/${encodeURIComponent(watch.id)}/run`,
                          {
                            method: "POST",
                            headers: { "Content-Type": "application/json" },
                            body: JSON.stringify({
                              expected_plan_revision: watch.plan_revision,
                            }),
                          },
                          `Triggered source watch "${watch.id}".`,
                          "Failed to run source watch",
                          setWatchesError,
                        )
                      }
                    >
                      <span>Run Now</span>
                    </PixelButton>
                    <PixelButton
                      variant={ButtonVariant.Secondary}
                      disabled={busyKey !== null || !canPauseResume}
                      onClick={() => {
                        const nextState =
                          watch.state === SourceWatchState.Paused
                            ? SourceWatchState.Active
                            : SourceWatchState.Paused;
                        void runAction(
                          `watch:toggle:${watch.id}`,
                          "watches",
                          `/api/capabilities/source-watches/${encodeURIComponent(watch.id)}`,
                          {
                            method: "PATCH",
                            headers: { "Content-Type": "application/json" },
                            body: JSON.stringify({
                              expected_plan_revision: watch.plan_revision,
                              state: nextState,
                            }),
                          },
                          `${nextState === SourceWatchState.Active ? "Resumed" : "Paused"} source watch "${watch.id}".`,
                          "Failed to update source watch",
                          setWatchesError,
                        );
                      }}
                    >
                      <span>{watch.state === SourceWatchState.Paused ? "Resume" : "Pause"}</span>
                    </PixelButton>
                    {canCancelJob ? (
                      <PixelButton
                        variant={ButtonVariant.Danger}
                        disabled={busyKey !== null}
                        onClick={() =>
                          void runAction(
                            `watch:cancel:${watch.id}`,
                            "watches",
                            `/api/capabilities/source-watches/${encodeURIComponent(watch.id)}/cancel`,
                            {
                              method: "POST",
                              headers: { "Content-Type": "application/json" },
                              body: JSON.stringify({
                                job_id: watch.active_job_id,
                                expected_plan_revision: watch.plan_revision,
                                expected_fencing_token: watch.active_job_fence,
                              }),
                            },
                            `Cancelled active watch job for "${watch.id}".`,
                            "Failed to cancel watch job",
                            setWatchesError,
                          )
                        }
                      >
                        <span>Cancel Job</span>
                      </PixelButton>
                    ) : null}
                  </div>
                </li>
              );
            })}
          </ul>
        )}
      </PixelFrame>

      {/* Governed Schedules */}
      <PixelFrame className="px-card" data-testid="governed-schedules-section-card">
        <div className="px-row-between">
          <h3 className="px-title">Governed Schedules</h3>
          <PixelBadge tone={schedules.length > 0 ? BadgeTone.Working : BadgeTone.Off}>
            {schedules.length}
          </PixelBadge>
        </div>
        {schedulesError ? (
          <div className="px-muted" data-testid="governed-schedules-error">{schedulesError}</div>
        ) : null}
        {schedules.length === 0 ? (
          !schedulesError ? <div className="px-muted">No governed schedules configured.</div> : null
        ) : (
          <ul className="px-list">
            {schedules.map((binding) => {
              const canPauseResume =
                binding.state === GovernedScheduleState.Active
                || binding.state === GovernedScheduleState.Paused;
              const canRevoke =
                binding.state !== GovernedScheduleState.Revoked
                && binding.state !== GovernedScheduleState.Expired;
              return (
                <li
                  key={binding.binding_id}
                  className="px-list-item"
                  data-testid={`schedule-item-${binding.binding_id}`}
                >
                  <div className="px-row-between">
                    <strong>{binding.action_type || binding.capability_id}</strong>
                    <div className="px-row-gap">
                      <PixelBadge tone={stateBadgeTone(binding.state)}>{binding.state}</PixelBadge>
                      <PixelBadge tone={BadgeTone.Off}>rev {binding.binding_revision}</PixelBadge>
                    </div>
                  </div>
                  <div className="px-muted">
                    {formatCadence(binding.cadence)}
                    {binding.latest_occurrence?.state
                      ? ` · Latest run: ${binding.latest_occurrence.state}`
                      : ""}
                    {binding.expires_at ? ` · Expires: ${binding.expires_at}` : ""}
                  </div>
                  <div className="px-row-gap">
                    <PixelButton
                      variant={ButtonVariant.Secondary}
                      disabled={busyKey !== null || !canPauseResume}
                      onClick={() => {
                        const action =
                          binding.state === GovernedScheduleState.Paused ? "resume" : "pause";
                        void runAction(
                          `schedule:${action}:${binding.binding_id}`,
                          "schedules",
                          `/api/governed-schedules/${encodeURIComponent(binding.binding_id)}`,
                          {
                            method: "PATCH",
                            headers: { "Content-Type": "application/json" },
                            body: JSON.stringify({
                              expected_binding_revision: binding.binding_revision,
                              action,
                              idempotency_key: makeIdempotencyKey(`sched-${action}`),
                            }),
                          },
                          `${action === "resume" ? "Resumed" : "Paused"} schedule "${binding.binding_id}".`,
                          `Failed to ${action} schedule`,
                          setSchedulesError,
                        );
                      }}
                    >
                      <span>{binding.state === GovernedScheduleState.Paused ? "Resume" : "Pause"}</span>
                    </PixelButton>
                    <PixelButton
                      variant={ButtonVariant.Danger}
                      disabled={busyKey !== null || !canRevoke}
                      onClick={() =>
                        void runAction(
                          `schedule:revoke:${binding.binding_id}`,
                          "schedules",
                          `/api/governed-schedules/${encodeURIComponent(binding.binding_id)}/revoke`,
                          {
                            method: "POST",
                            headers: { "Content-Type": "application/json" },
                            body: JSON.stringify({
                              expected_binding_revision: binding.binding_revision,
                              idempotency_key: makeIdempotencyKey("sched-revoke"),
                              reason: "Revoked from Quest Log",
                            }),
                          },
                          `Revoked schedule "${binding.binding_id}".`,
                          "Failed to revoke schedule",
                          setSchedulesError,
                        )
                      }
                    >
                      <span>Revoke</span>
                    </PixelButton>
                  </div>
                </li>
              );
            })}
          </ul>
        )}
      </PixelFrame>
      {/* Proactive Research Blueprints & Daily Dossiers */}
      <ResearchRoutinesPanel bridge={bridge} onOpenSettings={onOpenSettings} />
    </div>
  );
}
