import { useEffect, useRef, useState } from "react";
import type { SeraphHostBridge } from "../runtime/hostBridge";
import { BadgeTone, ButtonVariant, FrameVariant, type TodaySourcePill } from "../types";
import { PixelBadge, PixelButton, PixelFrame } from "./primitives";

export interface TodayStripProps {
  bridge: SeraphHostBridge;
  mobileLocked: boolean | null;
  activeWorkCount: number;
  onDiscussInSanctum?: (prompt: string) => void;
  onOpenConnectors?: (focusTarget?: string) => void;
}

enum TodayPillActionMode {
  Ask = "ask",
  Connect = "connect",
  None = "none",
}

interface ResolvedTodaySourcePill extends TodaySourcePill {
  actionMode: TodayPillActionMode;
  focusTarget?: string;
}

function summarizeConnections(payload: unknown): { total: number; ready: number } {
  if (!payload || typeof payload !== "object") return { total: 0, ready: 0 };
  const list = (payload as { connections?: unknown }).connections;
  if (!Array.isArray(list)) return { total: 0, ready: 0 };
  const ready = list.filter((item) => {
    if (!item || typeof item !== "object") return false;
    const state = String((item as { state?: unknown }).state ?? "").toLowerCase();
    return state === "ready" || state === "verified" || state === "active";
  }).length;
  return { total: list.length, ready };
}

export function TodayStrip({
  bridge,
  mobileLocked,
  activeWorkCount,
  onDiscussInSanctum,
  onOpenConnectors,
}: TodayStripProps) {
  const [sourcePills, setSourcePills] = useState<ResolvedTodaySourcePill[]>([]);
  const mountedRef = useRef(true);
  const loadSeqRef = useRef(0);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      loadSeqRef.current += 1;
    };
  }, []);

  useEffect(() => {
    if (mobileLocked !== false) {
      setSourcePills([]);
      return;
    }
    const seq = ++loadSeqRef.current;
    const isCurrent = () => mountedRef.current && loadSeqRef.current === seq;

    const load = async () => {
      const results = await Promise.allSettled([
        bridge.apiFetch("/api/capabilities/mail/connections", { cache: "no-store" }),
        bridge.apiFetch("/api/calendar/connections", { cache: "no-store" }),
        bridge.apiFetch("/api/capabilities/github/activity", { cache: "no-store" }),
        bridge.apiFetch("/api/capabilities/forgejo/connection", { cache: "no-store" }),
      ]);
      if (!isCurrent()) return;
      const [mailRes, calRes, ghRes, fjRes] = results;
      const next: ResolvedTodaySourcePill[] = [];

      // Gmail
      if (mailRes.status === "fulfilled" && mailRes.value.ok) {
        try {
          const { total, ready } = summarizeConnections(await mailRes.value.json());
          next.push({
            id: "mail",
            label: "Mail",
            detail: total === 0 ? "Off" : `${ready}/${total} ready`,
            tone: ready > 0 ? BadgeTone.Ready : total > 0 ? BadgeTone.NeedsYou : BadgeTone.Off,
            prompt: "Summarize what needs attention in my connected email today.",
            actionMode: ready > 0 ? TodayPillActionMode.Ask : TodayPillActionMode.Connect,
            focusTarget: "connector:gmail",
          });
        } catch {
          next.push({
            id: "mail",
            label: "Mail",
            detail: "Unavailable",
            tone: BadgeTone.Off,
            prompt: "Check my email connection status.",
            actionMode: TodayPillActionMode.None,
          });
        }
      }

      // Calendar
      if (calRes.status === "fulfilled" && calRes.value.ok) {
        try {
          const { total, ready } = summarizeConnections(await calRes.value.json());
          next.push({
            id: "calendar",
            label: "Calendar",
            detail: total === 0 ? "Off" : `${ready}/${total} ready`,
            tone: ready > 0 ? BadgeTone.Ready : total > 0 ? BadgeTone.NeedsYou : BadgeTone.Off,
            prompt: "What is on my connected calendar for today?",
            actionMode: ready > 0 ? TodayPillActionMode.Ask : TodayPillActionMode.Connect,
            focusTarget: "connector:calendar",
          });
        } catch {
          next.push({
            id: "calendar",
            label: "Calendar",
            detail: "Unavailable",
            tone: BadgeTone.Off,
            prompt: "Check my calendar connection status.",
            actionMode: TodayPillActionMode.None,
          });
        }
      }

      // GitHub Activity
      if (ghRes.status === "fulfilled" && ghRes.value.ok) {
        try {
          const data = (await ghRes.value.json()) as {
            source?: { state?: string; identity_login?: string | null } | null;
          };
          const state = String(data?.source?.state ?? "off").toLowerCase();
          const active = state === "active" || state === "ready" || state === "verified";
          next.push({
            id: "github",
            label: "GitHub",
            detail: active ? data?.source?.identity_login || "Active" : "Off",
            tone: active ? BadgeTone.Ready : BadgeTone.Off,
            prompt: "Summarize my recent GitHub activity.",
            actionMode: active ? TodayPillActionMode.Ask : TodayPillActionMode.Connect,
            focusTarget: "connector:github",
          });
        } catch {
          next.push({
            id: "github",
            label: "GitHub",
            detail: "Unavailable",
            tone: BadgeTone.Off,
            prompt: "Check my GitHub activity connection status.",
            actionMode: TodayPillActionMode.None,
          });
        }
      }

      // Forgejo
      if (fjRes.status === "fulfilled" && fjRes.value.ok) {
        try {
          const data = (await fjRes.value.json()) as {
            configured?: boolean;
            state?: string;
            provider_login?: string;
          };
          const state = String(data?.state ?? "").toLowerCase();
          const ready = Boolean(data?.configured) && (state === "ready" || state === "verified" || state === "active");
          next.push({
            id: "forgejo",
            label: "Forgejo",
            detail: ready ? data?.provider_login || "Ready" : data?.configured ? state || "Needs check" : "Off",
            tone: ready ? BadgeTone.Ready : data?.configured ? BadgeTone.NeedsYou : BadgeTone.Off,
            prompt: "Summarize my Forgejo connection and open work.",
            actionMode: ready ? TodayPillActionMode.Ask : TodayPillActionMode.Connect,
            focusTarget: "connector:forgejo",
          });
        } catch {
          next.push({
            id: "forgejo",
            label: "Forgejo",
            detail: "Unavailable",
            tone: BadgeTone.Off,
            prompt: "Check my Forgejo connection status.",
            actionMode: TodayPillActionMode.None,
          });
        }
      }

      if (isCurrent()) setSourcePills(next);
    };

    void load();
  }, [bridge, mobileLocked]);

  if (mobileLocked !== false) {
    return null;
  }

  const allPills: ResolvedTodaySourcePill[] = [
    {
      id: "workboard",
      label: "WorkBoard",
      detail: `${activeWorkCount} active`,
      tone: activeWorkCount > 0 ? BadgeTone.Working : BadgeTone.Off,
      prompt: "Give me a concise brief on my active WorkBoard tasks.",
      actionMode: TodayPillActionMode.Ask,
    },
    ...sourcePills,
  ];

  return (
    <PixelFrame variant={FrameVariant.Recessed} className="px-card" data-testid="today-strip">
      <div className="px-row-between" style={{ flexWrap: "wrap", gap: "8px" }}>
        <span className="px-label">Today</span>
        <div className="px-row-gap" style={{ flexWrap: "wrap" }}>
          {allPills.map((pill) => (
            <div key={pill.id} className="px-row-gap" style={{ gap: "4px" }}>
              <PixelBadge tone={pill.tone}>
                {pill.label}: {pill.detail}
              </PixelBadge>
              {pill.actionMode === TodayPillActionMode.Ask && onDiscussInSanctum ? (
                <PixelButton
                  variant={ButtonVariant.Ghost}
                  onClick={() => onDiscussInSanctum(pill.prompt)}
                  aria-label={`Ask Seraph about ${pill.label}`}
                >
                  <span>Ask</span>
                </PixelButton>
              ) : pill.actionMode === TodayPillActionMode.Connect && onOpenConnectors ? (
                <PixelButton
                  variant={ButtonVariant.Ghost}
                  onClick={() => onOpenConnectors(pill.focusTarget)}
                  aria-label={`Connect ${pill.label} in Settings`}
                >
                  <span>Connect</span>
                </PixelButton>
              ) : null}
            </div>
          ))}
        </div>
      </div>
    </PixelFrame>
  );
}
