import { useCallback, useMemo, useRef, useState } from "react";
import { API_URL } from "../../../config/constants";
import type { CockpitData } from "../../../hooks/useCockpitData";
import { buildActivityLedgerGroups, deriveActivitySummary, normalizeActivityLedgerEntry } from "../activityLedgerModel";
import type {
  ActivityLedgerEntry,
  ActivityLedgerFilter,
  ActivityLedgerSummary,
  GuardianMemoryLiveControl,
  OperatorBenchmarkProof,
  OperatorGuardianState,
  OperatorM8GuardianBrain,
} from "../cockpitViewTypes";
import {
  normalizeGuardianMemoryLiveControl,
  normalizeOperatorGuardianState,
  normalizeOperatorM8GuardianBrain,
} from "../guardianStateModel";
import { normalizeOperatorBenchmarkProof } from "../operatorBenchmarkModel";

export interface OperatorDeepPanesInputs {
  cockpitData: CockpitData;
  sessionId: string | null;
}

/** Activity ledger, benchmark, guardian memory and M8 brain panes, loaded on demand. Moved verbatim from CockpitView (#1529). */
export function useOperatorDeepPanes({ cockpitData, sessionId }: OperatorDeepPanesInputs) {
  const [activityLedger, setActivityLedger] = useState<ActivityLedgerEntry[]>([]);
  const [activitySummary, setActivitySummary] = useState<ActivityLedgerSummary | null>(null);
  const [operatorBenchmarkProof, setOperatorBenchmarkProof] = useState<OperatorBenchmarkProof | null>(null);
  const [operatorGuardianState, setOperatorGuardianState] = useState<OperatorGuardianState | null>(null);
  const [guardianMemoryLiveControl, setGuardianMemoryLiveControl] = useState<GuardianMemoryLiveControl | null>(null);
  const [operatorM8GuardianBrain, setOperatorM8GuardianBrain] = useState<OperatorM8GuardianBrain | null>(null);
  const [activityFilter, setActivityFilter] = useState<ActivityLedgerFilter>("all");
  const activityLedgerScopeRef = useRef<string>("");

  const loadActivityLedger = useCallback(async () => {
    cockpitData.updateDeepPaneState("activity", "loading");
    const activityLedgerScope = sessionId ?? "__all__";
    const result = await cockpitData.fetchCockpitJson(`${API_URL}/api/activity/ledger?limit=40${sessionId ? `&session_id=${encodeURIComponent(sessionId)}` : ""}`, 5000);
    if (
      result.ok
      && result.payload
      && typeof result.payload === "object"
      && Array.isArray((result.payload as { items?: unknown }).items)
    ) {
      const payload = result.payload as { items?: unknown; summary?: unknown };
      const items = Array.isArray(payload.items)
        ? payload.items.flatMap((item) => (item && typeof item === "object" && !Array.isArray(item)
          ? [normalizeActivityLedgerEntry(item as Record<string, unknown>)]
          : []))
        : [];
      const derivedSummary = deriveActivitySummary(items);
      setActivityLedger(items);
      setActivitySummary(
        payload.summary && typeof payload.summary === "object"
          ? ({ ...derivedSummary, ...(payload.summary as Partial<ActivityLedgerSummary>) } as ActivityLedgerSummary)
          : derivedSummary,
      );
      activityLedgerScopeRef.current = activityLedgerScope;
      cockpitData.markDeepPaneLoaded("activity", true);
      return;
    }
    if (activityLedgerScopeRef.current !== activityLedgerScope) {
      setActivityLedger([]);
      setActivitySummary(deriveActivitySummary([]));
      activityLedgerScopeRef.current = activityLedgerScope;
      cockpitData.updateDeepPaneState("activity", "failed");
      return;
    }
    cockpitData.markDeepPaneLoaded("activity", false);
  }, [cockpitData.fetchCockpitJson, cockpitData.markDeepPaneLoaded, sessionId, cockpitData.updateDeepPaneState]);

  const loadGuardianMemory = useCallback(async () => {
    cockpitData.updateDeepPaneState("guardian_memory", "loading");
    const result = await cockpitData.fetchCockpitJson(`${API_URL}/api/operator/guardian-memory-live-control${sessionId ? `?owner_session_id=${encodeURIComponent(sessionId)}` : ""}`, 5000);
    if (result.ok) {
      setGuardianMemoryLiveControl(normalizeGuardianMemoryLiveControl(result.payload));
      cockpitData.markDeepPaneLoaded("guardian_memory", true);
      return;
    }
    cockpitData.markDeepPaneLoaded("guardian_memory", false);
  }, [cockpitData.fetchCockpitJson, cockpitData.markDeepPaneLoaded, sessionId, cockpitData.updateDeepPaneState]);

  const loadBenchmarkProof = useCallback(async () => {
    cockpitData.updateDeepPaneState("benchmark", "loading");
    const [benchmarkProofResult, guardianStateResult] = await cockpitData.fetchCockpitBatch([
      () => cockpitData.fetchCockpitJson(`${API_URL}/api/operator/benchmark-proof`, 5000),
      () => cockpitData.fetchCockpitJson(`${API_URL}/api/operator/guardian-state${sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : ""}`, 5000),
    ], undefined, 2);
    if (benchmarkProofResult.ok) setOperatorBenchmarkProof(normalizeOperatorBenchmarkProof(benchmarkProofResult.payload));
    if (guardianStateResult.ok) setOperatorGuardianState(normalizeOperatorGuardianState(guardianStateResult.payload));
    cockpitData.markDeepPaneLoaded("benchmark", benchmarkProofResult.ok || guardianStateResult.ok);
  }, [cockpitData.fetchCockpitBatch, cockpitData.fetchCockpitJson, cockpitData.markDeepPaneLoaded, sessionId, cockpitData.updateDeepPaneState]);

  const loadM8GuardianBrain = useCallback(async () => {
    cockpitData.updateDeepPaneState("m8", "loading");
    const result = await cockpitData.fetchCockpitJson(`${API_URL}/api/operator/m8-guardian-brain${sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : ""}`, 5000);
    if (result.ok) {
      setOperatorM8GuardianBrain(normalizeOperatorM8GuardianBrain(result.payload));
      cockpitData.markDeepPaneLoaded("m8", true);
      return;
    }
    cockpitData.markDeepPaneLoaded("m8", false);
  }, [cockpitData.fetchCockpitJson, cockpitData.markDeepPaneLoaded, sessionId, cockpitData.updateDeepPaneState]);

  const allActivityGroups = useMemo(
    () => buildActivityLedgerGroups(activityLedger),
    [activityLedger],
  );
  const visibleActivityGroups = useMemo(
    () => (activityFilter === "all"
      ? allActivityGroups
      : allActivityGroups.filter(
        (group) =>
          group.lead.category === activityFilter
          || group.children.some((child) => child.item?.category === activityFilter),
      )),
    [activityFilter, allActivityGroups],
  );
  const activitySpendByCapabilityFamily = useMemo(
    () => (activitySummary?.llm_cost_by_capability_family ?? []).slice(0, 3),
    [activitySummary],
  );
  const activitySpendByRuntimePath = useMemo(
    () => (activitySummary?.llm_cost_by_runtime_path ?? []).slice(0, 3),
    [activitySummary],
  );

  return {
    activitySummary, operatorBenchmarkProof, operatorGuardianState, guardianMemoryLiveControl,
    operatorM8GuardianBrain, activityFilter, setActivityFilter, loadActivityLedger, loadGuardianMemory,
    loadBenchmarkProof, loadM8GuardianBrain, visibleActivityGroups, activitySpendByCapabilityFamily,
    activitySpendByRuntimePath,
  };
}

export type OperatorDeepPanes = ReturnType<typeof useOperatorDeepPanes>;
