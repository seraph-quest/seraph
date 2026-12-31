import { useEffect, useRef, useCallback } from "react";
import { API_URL, WS_URL, WS_RECONNECT_DELAY_MS, WS_PING_INTERVAL_MS } from "../config/constants";
import { apiFetch } from "../lib/api";
import { signalAuthRequired } from "../lib/operatorAuthEvents";
import {
  announceWebSocketClose,
  cordisUnavailableChatText,
  INTERFACE_DOMAIN_RETRY_EVENT,
  isCordisUnavailableBlock,
  parseInterfaceDomainBlock,
} from "../lib/interfaceDomainBlock";
import { useChatStore } from "../stores/chatStore";
import { useCoachDockStore } from "../stores/coachDockStore";
import { detectToolFromStep } from "../lib/toolParser";
import { getIdleState, getThinkingState } from "../lib/animationStateMachine";
import { appEventBus } from "../lib/appEventBus";
import { settingsSectionFrom } from "../lib/settingsNavigation";
import type { AmbientState, ChatMessage, ChatUIContext, ConnectionStatus, SessionContinuityState, WSResponse } from "../types";

function makeId(): string {
  return Date.now().toString(36) + Math.random().toString(36).slice(2, 7);
}

const WS_BACKOFF_MAX_MS = 30_000;
const MAX_APPROVAL_PERMISSION_BYTES = 128;

function boundedApprovalPermissions(value: unknown): string[] {
  return Array.isArray(value)
    ? value.filter((item): item is string => typeof item === "string"
      && item.trim().length > 0
      && item.length <= MAX_APPROVAL_PERMISSION_BYTES
      && !item.includes("\u0000"))
    : [];
}

export const WS_RESPONSE_TIMEOUT_MS = 130_000;
export const REST_RESPONSE_TIMEOUT_MS = 130_000;
export const ONBOARDING_SKIP_ACK_TIMEOUT_MS = 10_000;

export function isOnboardingSkipAcknowledgement(
  data: Pick<WSResponse, "type" | "content" | "reason">,
): boolean {
  return data.type === "final"
    && (data.reason === "onboarding_skipped"
      || (typeof data.content === "string" && /^onboarding skipped\b/i.test(data.content.trim())));
}

/** Resolve proxy-relative WebSocket paths against the cockpit origin. */
export function resolveWebSocketUrl(value: string, locationHref?: string): string {
  if (!value.startsWith("/")) return value;
  const base = locationHref ?? window.location.href;
  const origin = base.replace(/^http:/, "ws:").replace(/^https:/, "wss:");
  return new URL(value, origin).toString();
}
const ACTIVE_RESPONSE_TYPES = new Set([
  "status",
  "step",
  "delta",
  "final",
  "error",
  "approval_required",
  "clarification_required",
]);

export function shouldAcceptActiveResponseSession(
  currentSessionId: string | null,
  responseSessionId: string | null | undefined,
  responseType: WSResponse["type"],
  isAgentBusy: boolean,
): boolean {
  if (!responseSessionId || !currentSessionId || currentSessionId === responseSessionId) {
    return true;
  }
  return isAgentBusy && ACTIVE_RESPONSE_TYPES.has(responseType);
}

export type StreamingMessageState = { id: string; sessionId: string | null; content: string } | null;

const VALID_STREAM_VERIFICATION_STATES: ReadonlySet<string> = new Set([
  "unverified_stream",
  "receipt_verified",
  "receipt_failed",
]);

function normalizeVerificationState(value: unknown): string | null {
  return typeof value === "string" && VALID_STREAM_VERIFICATION_STATES.has(value)
    ? value
    : null;
}

export function reduceAssistantDelta(
  messages: ChatMessage[],
  current: StreamingMessageState,
  data: Pick<WSResponse, "content" | "session_id" | "verification_state">,
  id: string,
  timestamp: number,
): { messages: ChatMessage[]; streaming: NonNullable<StreamingMessageState> } {
  const sessionId = data.session_id || null;
  const normalizedVerification = normalizeVerificationState(data.verification_state);
  const verificationPatch = normalizedVerification ? { verificationState: normalizedVerification } : {};
  if (!current || current.sessionId !== sessionId) {
    return {
      streaming: { id, sessionId, content: data.content },
      messages: [
        ...messages,
        {
          id,
          role: "agent",
          content: data.content,
          timestamp,
          sessionId,
          ...verificationPatch,
        },
      ],
    };
  }

  const nextContent = current.content + data.content;
  return {
    streaming: { ...current, content: nextContent },
    messages: messages.map((message) =>
      message.id === current.id
        ? { ...message, content: nextContent, timestamp, ...verificationPatch }
        : message,
    ),
  };
}

export function reconcileStreamedFinalAnswer(
  messages: ChatMessage[],
  current: StreamingMessageState,
  data: Pick<WSResponse, "content" | "session_id" | "verification_state">,
  timestamp: number,
): { messages: ChatMessage[]; reconciled: boolean } {
  if (!current || current.sessionId !== (data.session_id || null)) {
    return { messages, reconciled: false };
  }
  const normalizedVerification = normalizeVerificationState(data.verification_state);
  const verificationPatch = normalizedVerification ? { verificationState: normalizedVerification } : {};
  return {
    reconciled: true,
    messages: messages.map((message) =>
      message.id === current.id
        ? { ...message, content: data.content, timestamp, sessionId: data.session_id, ...verificationPatch }
        : message,
    ),
  };
}

type ClarificationPayload = {
  content?: string;
  message?: string;
  question?: string;
  reason?: string;
  options?: string[];
};

export function resolveClarificationSessionId(
  detail: Record<string, unknown> | null | undefined,
  fallbackSessionId: string | null,
): string | null {
  return typeof detail?.session_id === "string" ? detail.session_id : fallbackSessionId;
}

/** A chat error; a route block also carries its code, recovery action and Settings section (#1280). */
export function buildWsErrorMessage(data: WSResponse, id: string, timestamp: number): ChatMessage {
  const settingsSection = settingsSectionFrom(data.settings_section);
  return {
    id,
    role: "error",
    content: data.content,
    timestamp,
    sessionId: data.session_id,
    ...(typeof data.code === "string" ? { code: data.code } : {}),
    ...(typeof data.recovery_action === "string" ? { recoveryAction: data.recovery_action } : {}),
    ...(settingsSection ? { settingsSection } : {}),
  };
}

/**
 * The chat error for a message refused because the Cordis runtime is not
 * available (a typed interface 503, #1210), or `null` for any other answer.
 * One plain sentence, with the "Open Settings" link to the runtime host fix (#1280).
 */
export function buildCordisUnavailableMessage(status: number, body: unknown, base: ChatMessage): ChatMessage | null {
  const block = parseInterfaceDomainBlock(status, body);
  if (!block || !isCordisUnavailableBlock(block)) return null;
  return {
    ...base,
    role: "error",
    content: cordisUnavailableChatText(block),
    code: block.reason,
    ...(block.recoveryAction ? { recoveryAction: block.recoveryAction } : {}),
    settingsSection: "runtime-host",
  };
}

export function buildClarificationMessage(
  detail: ClarificationPayload,
  sessionId: string | null,
): ChatMessage {
  return {
    id: makeId(),
    role: "clarification",
    content: detail.message ?? detail.content ?? "I need one more detail before I can continue.",
    timestamp: Date.now(),
    sessionId,
    clarificationQuestion: detail.question,
    clarificationReason: detail.reason,
    clarificationOptions: Array.isArray(detail.options) ? detail.options : undefined,
  };
}

export function useWebSocket() {
  const wsRef = useRef<WebSocket | null>(null);
  const pingRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const reconnectRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const connectTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const responseTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const backoffRef = useRef(WS_RECONNECT_DELAY_MS);
  // The last close was a blocked interface (#1352): wait for the operator's Reconnect.
  const blockedRef = useRef(false);
  const pendingResumeRef = useRef<{ sessionId: string | null; message: string } | null>(null);
  const streamingMessageRef = useRef<StreamingMessageState>(null);
  const pendingCoachJournalRefreshRef = useRef(false);
  const onboardingSkipResolverRef = useRef<((completed: boolean) => void) | null>(null);
  const onboardingSkipTimeoutRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const settleOnboardingSkip = useCallback((completed: boolean) => {
    if (onboardingSkipTimeoutRef.current) {
      clearTimeout(onboardingSkipTimeoutRef.current);
      onboardingSkipTimeoutRef.current = null;
    }
    const resolve = onboardingSkipResolverRef.current;
    onboardingSkipResolverRef.current = null;
    resolve?.(completed);
  }, []);

  const fallbackPendingOnboardingSkip = useCallback(() => {
    const resolve = onboardingSkipResolverRef.current;
    if (!resolve) return false;
    onboardingSkipResolverRef.current = null;
    if (onboardingSkipTimeoutRef.current) {
      clearTimeout(onboardingSkipTimeoutRef.current);
      onboardingSkipTimeoutRef.current = null;
    }
    void useChatStore.getState().skipOnboarding()
      .then(resolve)
      .catch(() => resolve(false));
    return true;
  }, []);

  const addMessage = useCallback((message: ChatMessage) => {
    useChatStore.getState().addMessage(message);
  }, []);
  const setSessionId = useCallback((sessionId: string) => {
    useChatStore.getState().setSessionId(sessionId);
  }, []);
  const setConnectionStatus = useCallback((status: ConnectionStatus) => {
    useChatStore.getState().setConnectionStatus(status);
  }, []);
  const setAgentBusy = useCallback((busy: boolean) => {
    useChatStore.getState().setAgentBusy(busy);
  }, []);
  const setAmbientState = useCallback((state: AmbientState) => {
    useChatStore.getState().setAmbientState(state);
  }, []);
  const setChatPanelOpen = useCallback((open: boolean) => {
    useChatStore.getState().setChatPanelOpen(open);
  }, []);
  const markSessionContinuity = useCallback((sessionId: string, state: SessionContinuityState) => {
    useChatStore.getState().markSessionContinuity(sessionId, state);
  }, []);

  const onThinking = useCallback(() => {
    const thinking = getThinkingState();
    useChatStore.getState().setAgentVisual({
      animationState: "thinking",
      positionX: thinking.positionX,
      speechText: null,
    });
  }, []);
  const onToolDetected = useCallback((_toolName: string, stepContent?: string) => {
    useChatStore.getState().setAgentVisual({
      animationState: "casting",
      speechText: stepContent ?? null,
    });
  }, []);
  const onFinalAnswer = useCallback((answer: string) => {
    const idle = getIdleState();
    useChatStore.getState().setAgentVisual({
      animationState: "speaking",
      positionX: idle.positionX,
      speechText: answer.length > 80 ? answer.slice(0, 80) + "..." : answer,
    });
  }, []);

  const onToolDetectedRef = useRef(onToolDetected);
  const onFinalAnswerRef = useRef(onFinalAnswer);
  onToolDetectedRef.current = onToolDetected;
  onFinalAnswerRef.current = onFinalAnswer;

  const buildUserMessage = useCallback((message: string): ChatMessage => ({
    id: makeId(),
    role: "user",
    content: message,
    timestamp: Date.now(),
    sessionId: useChatStore.getState().sessionId,
  }), []);

  const buildErrorMessage = useCallback((message: string): ChatMessage => ({
    id: makeId(),
    role: "error",
    content: message,
    timestamp: Date.now(),
    sessionId: useChatStore.getState().sessionId,
  }), []);

  const clearResponseTimeout = useCallback(() => {
    if (responseTimeoutRef.current) {
      clearTimeout(responseTimeoutRef.current);
      responseTimeoutRef.current = null;
    }
  }, []);

  const clearStreamingMessage = useCallback(() => {
    streamingMessageRef.current = null;
  }, []);

  const appendAssistantDelta = useCallback((data: WSResponse) => {
    const next = reduceAssistantDelta(
      useChatStore.getState().messages,
      streamingMessageRef.current,
      data,
      makeId(),
      Date.now(),
    );
    streamingMessageRef.current = next.streaming;
    useChatStore.getState().setMessages(next.messages);
  }, []);

  const reconcileFinalAnswer = useCallback((data: WSResponse): boolean => {
    const next = reconcileStreamedFinalAnswer(
      useChatStore.getState().messages,
      streamingMessageRef.current,
      data,
      Date.now(),
    );
    if (!next.reconciled) {
      return false;
    }
    useChatStore.getState().setMessages(next.messages);
    streamingMessageRef.current = null;
    return true;
  }, []);

  const sendSocketMessage = useCallback(
    (
      message: string,
      sessionId: string | null,
      echoUser: boolean,
      messageType: "message" | "resume_message" = "message",
      uiContext?: ChatUIContext,
    ) => {
      if (!wsRef.current || wsRef.current.readyState !== WebSocket.OPEN) return false;

      try {
        setAgentBusy(true);
        pendingCoachJournalRefreshRef.current = false;
        onThinking();

        if (echoUser) {
          addMessage(buildUserMessage(message));
        }

        wsRef.current.send(
          JSON.stringify({
            type: messageType,
            message,
            session_id: sessionId,
            ...(uiContext !== undefined ? { ui_context: uiContext } : {}),
          })
        );
        clearResponseTimeout();
        responseTimeoutRef.current = setTimeout(() => {
          if (wsRef.current?.readyState === WebSocket.OPEN) {
            wsRef.current.close();
          }
          setAgentBusy(false);
          setConnectionStatus("disconnected");
          addMessage(buildErrorMessage(
            "Seraph did not return a response in time. The live link was reset; send again to use the direct chat fallback."
          ));
        }, WS_RESPONSE_TIMEOUT_MS);
        return true;
      } catch {
        clearResponseTimeout();
        setAgentBusy(false);
        addMessage(buildErrorMessage("Message delivery failed."));
        return false;
      }
    },
    [addMessage, buildErrorMessage, buildUserMessage, clearResponseTimeout, setAgentBusy, setConnectionStatus, onThinking]
  );
  const sendSocketMessageRef = useRef(sendSocketMessage);

  useEffect(() => {
    sendSocketMessageRef.current = sendSocketMessage;
  }, [sendSocketMessage]);

  const sendRestMessage = useCallback(async (message: string, sessionId: string | null, uiContext?: ChatUIContext) => {
    setAgentBusy(true);
    onThinking();
    addMessage(buildUserMessage(message));
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), REST_RESPONSE_TIMEOUT_MS);

    try {
      const response = await apiFetch(`${API_URL}/api/chat`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        signal: controller.signal,
        body: JSON.stringify({
          message,
          session_id: sessionId,
          ...(uiContext !== undefined ? { ui_context: uiContext } : {}),
        }),
      });

      const payload = await response.json().catch(() => null);
      if (!response.ok) {
        const detail = payload?.detail ?? payload;

        if (response.status === 409 && detail?.type === "approval_required") {
          const approvalMsg: ChatMessage = {
            id: makeId(),
            role: "approval",
            content: detail.message ?? "Approval required before continuing.",
            timestamp: Date.now(),
            sessionId,
            approvalId: detail.approval_id,
            toolUsed: detail.tool_name,
            riskLevel: detail.risk_level,
            localHostExecutionRequired: detail.local_host_execution_required === true,
            requiredPermissions: boundedApprovalPermissions(detail.required_permissions),
            approvalStatus: "pending",
          };
          addMessage(approvalMsg);
          return false;
        }

        if (response.status === 409 && detail?.type === "clarification_required") {
          const nextSessionId = resolveClarificationSessionId(detail, sessionId);
          if (nextSessionId) {
            setSessionId(nextSessionId);
          }
          addMessage(buildClarificationMessage(detail, nextSessionId));
          await useChatStore.getState().loadSessions();
          return false;
        }

        // Chat refused because the Cordis runtime is not available (#1210): say so, and link the fix (#1280).
        const blocked = buildCordisUnavailableMessage(response.status, payload, buildErrorMessage(""));
        if (blocked) {
          addMessage(blocked);
          return false;
        }

        const messageText =
          (typeof detail === "string" && detail)
          || detail?.message
          || "Message delivery failed.";
        addMessage(buildErrorMessage(messageText));
        return false;
      }

      const nextSessionId = typeof payload?.session_id === "string" ? payload.session_id : sessionId;
      if (nextSessionId) {
        setSessionId(nextSessionId);
      }

      const responseText = typeof payload?.response === "string" ? payload.response : "";
      onFinalAnswerRef.current(responseText);
      addMessage({
        id: makeId(),
        role: "agent",
        content: responseText,
        timestamp: Date.now(),
        sessionId: nextSessionId,
      });

      await useChatStore.getState().fetchProfile();
      await useChatStore.getState().loadSessions();
      if (nextSessionId) {
        const updated = useChatStore.getState();
        const session = updated.sessions.find((item) => item.id === nextSessionId);
        if (session && session.title === "New Conversation") {
          await updated.generateSessionTitle(nextSessionId);
        }
      }

      return true;
    } catch (error) {
      const messageText =
        error instanceof DOMException && error.name === "AbortError"
          ? "Seraph did not return a response in time. The direct chat request was cancelled; send again when the backend is ready."
          : "Message delivery failed.";
      addMessage(buildErrorMessage(messageText));
      return false;
    } finally {
      clearTimeout(timeoutId);
      setAgentBusy(false);
    }
  }, [addMessage, buildErrorMessage, buildUserMessage, onThinking, setAgentBusy, setSessionId]);

  const connect = useCallback(() => {
    if (wsRef.current?.readyState === WebSocket.OPEN) return;

    setConnectionStatus("connecting");
    const ws = new WebSocket(resolveWebSocketUrl(WS_URL));
    wsRef.current = ws;
    if (connectTimeoutRef.current) {
      clearTimeout(connectTimeoutRef.current);
    }
    connectTimeoutRef.current = setTimeout(() => {
      if (wsRef.current === ws) {
        setConnectionStatus(ws.readyState === WebSocket.OPEN ? "connected" : "disconnected");
      }
    }, Math.max(WS_RECONNECT_DELAY_MS - 500, 1000));

    ws.onopen = () => {
      wsRef.current = ws;
      if (connectTimeoutRef.current) {
        clearTimeout(connectTimeoutRef.current);
        connectTimeoutRef.current = null;
      }
      setConnectionStatus("connected");
      blockedRef.current = false;
      backoffRef.current = WS_RECONNECT_DELAY_MS; // reset on successful connect
      if (reconnectRef.current) {
        clearTimeout(reconnectRef.current);
        reconnectRef.current = null;
      }
      useChatStore.getState().fetchProfile();
      useChatStore.getState().fetchToolRegistry();

      void useChatStore.getState().restoreLastSession();

      if (pendingResumeRef.current) {
        const pending = pendingResumeRef.current;
        pendingResumeRef.current = null;
        sendSocketMessageRef.current(pending.message, pending.sessionId, false, "resume_message");
      }

      pingRef.current = setInterval(() => {
        if (ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ type: "ping" }));
        }
      }, WS_PING_INTERVAL_MS);
    };

    ws.onmessage = (event) => {
      if (wsRef.current !== ws) return;
      setConnectionStatus("connected");
      try {
        const data: WSResponse = JSON.parse(event.data);

        if (data.type === "pong") return;

        if (data.session_id) {
          const current = useChatStore.getState().sessionId;
          if (!current) {
            setSessionId(data.session_id);
          } else if (current !== data.session_id) {
            if (shouldAcceptActiveResponseSession(
              current,
              data.session_id,
              data.type,
              useChatStore.getState().isAgentBusy,
            )) {
              setSessionId(data.session_id);
            } else {
              markSessionContinuity(data.session_id, "new_activity");
              void useChatStore.getState().loadSessions();
              return;
            }
          }
        }

        if (data.type === "status") {
          onToolDetectedRef.current("status", data.content);
          const statusMsg: ChatMessage = {
            id: makeId(),
            role: "status",
            content: data.content,
            timestamp: Date.now(),
            sessionId: data.session_id,
          };
          addMessage(statusMsg);
        } else if (data.type === "step") {
          clearStreamingMessage();
          const tool = detectToolFromStep(data.content);
          if (tool) {
            onToolDetectedRef.current(tool, data.content);
          }
          const isMutatingCoachCall = (tool && /^coach_(?:save_|keep_|log_)/.test(tool))
            || /\bcoach_(?:save_|keep_|log_)/i.test(data.content);
          const isMutatingCoachObservation = /^(?:Coach (?:pain|issue|win|principle|decision|self_image) (?:saved|draft):|Logged Coach exercise |Kept Coach )/i.test(data.content);
          if (isMutatingCoachCall) {
            pendingCoachJournalRefreshRef.current = true;
          } else if (pendingCoachJournalRefreshRef.current && isMutatingCoachObservation) {
            pendingCoachJournalRefreshRef.current = false;
            useCoachDockStore.getState().bumpJournalVersion();
          }

          const stepMsg: ChatMessage = {
            id: makeId(),
            role: "step",
            content: data.content,
            timestamp: Date.now(),
            sessionId: data.session_id,
            stepNumber: data.step ?? undefined,
            toolUsed: tool ?? undefined,
          };
          addMessage(stepMsg);
        } else if (data.type === "delta") {
          appendAssistantDelta(data);
        } else if (data.type === "final") {
          clearResponseTimeout();
          setAgentBusy(false);
          if (pendingCoachJournalRefreshRef.current) {
            pendingCoachJournalRefreshRef.current = false;
            useCoachDockStore.getState().bumpJournalVersion();
          }
          onFinalAnswerRef.current(data.content);

          if (isOnboardingSkipAcknowledgement(data)) {
            useChatStore.getState().setOnboardingCompleted(true);
            settleOnboardingSkip(true);
          }

          if (!reconcileFinalAnswer(data)) {
            const normalizedVerification = normalizeVerificationState(data.verification_state);
            const agentMsg: ChatMessage = {
              id: makeId(),
              role: "agent",
              content: data.content,
              timestamp: Date.now(),
              sessionId: data.session_id,
              ...(normalizedVerification ? { verificationState: normalizedVerification } : {}),
            };
            addMessage(agentMsg);
          }

          // Refresh session list and profile after a conversation turn
          useChatStore.getState().fetchProfile();
          useChatStore.getState().loadSessions().then(() => {
            // Auto-name session if still "New Conversation"
            if (data.session_id) {
              const updated = useChatStore.getState();
              const session = updated.sessions.find((s) => s.id === data.session_id);
              if (session && session.title === "New Conversation") {
                updated.generateSessionTitle(data.session_id);
              }
            }
          });
        } else if (data.type === "error") {
          clearResponseTimeout();
          setAgentBusy(false);
          pendingCoachJournalRefreshRef.current = false;
          clearStreamingMessage();

          const errorMsg = buildWsErrorMessage(data, makeId(), Date.now());
          addMessage(errorMsg);
        } else if (data.type === "approval_required") {
          clearResponseTimeout();
          setAgentBusy(false);
          pendingCoachJournalRefreshRef.current = false;
          clearStreamingMessage();

          const approvalMsg: ChatMessage = {
            id: makeId(),
            role: "approval",
            content: data.content,
            timestamp: Date.now(),
            sessionId: data.session_id,
            approvalId: data.approval_id,
            toolUsed: data.tool_name,
            riskLevel: data.risk_level,
            localHostExecutionRequired: data.local_host_execution_required === true,
            requiredPermissions: boundedApprovalPermissions(data.required_permissions),
            ...(typeof data.payload_digest === "string" ? { payloadDigest: data.payload_digest } : {}),
            ...(typeof data.expected_payload_digest === "string"
              ? { expectedPayloadDigest: data.expected_payload_digest }
              : {}),
            ...(typeof data.require_exact_payload_digest === "boolean"
              ? { requireExactPayloadDigest: data.require_exact_payload_digest }
              : {}),
            ...(typeof data.action_kind === "string" ? { actionKind: data.action_kind } : {}),
            ...(data.action_approval_card && typeof data.action_approval_card === "object"
              ? { actionApprovalCard: data.action_approval_card }
              : {}),
            approvalStatus: "pending",
          };
          addMessage(approvalMsg);
        } else if (data.type === "clarification_required") {
          clearResponseTimeout();
          setAgentBusy(false);
          clearStreamingMessage();

          addMessage(buildClarificationMessage(data, data.session_id));
        } else if (data.type === "proactive") {
          // Phase 3: Proactive messages from Seraph
          const proactiveMsg: ChatMessage = {
            id: makeId(),
            role: "proactive",
            content: data.content,
            timestamp: Date.now(),
            sessionId: data.session_id,
            interventionId: data.intervention_id,
            urgency: data.urgency ?? undefined,
            interventionType: data.intervention_type ?? undefined,
          };

          if (["alert", "advisory", "coach_checkin"].includes(data.intervention_type ?? "")) {
            setChatPanelOpen(true);
            addMessage(proactiveMsg);
          } else if (data.intervention_type === "nudge") {
            addMessage(proactiveMsg);
          } else {
            addMessage(proactiveMsg);
          }
        } else if (data.type === "ambient") {
          if (data.state) {
            setAmbientState(data.state as "idle" | "has_insight" | "goal_behind" | "on_track" | "waiting");
            useChatStore.getState().setAmbientTooltip(data.tooltip ?? "");
          }
        }
      } catch (err) {
        console.warn("Failed to parse WebSocket message:", err);
      }
    };

    ws.onclose = (event) => {
      if (wsRef.current !== ws) return;
      clearResponseTimeout();
      clearStreamingMessage();
      if (!fallbackPendingOnboardingSkip()) {
        settleOnboardingSkip(false);
      }
      setAgentBusy(false);
      if (connectTimeoutRef.current) {
        clearTimeout(connectTimeoutRef.current);
        connectTimeoutRef.current = null;
      }
      if (useChatStore.getState().connectionStatus === "connecting") {
        setConnectionStatus("disconnected");
      }
      setConnectionStatus("disconnected");
      wsRef.current = null;
      if (pingRef.current) clearInterval(pingRef.current);
      if (event.code === 4401) {
        signalAuthRequired();
        return;
      }
      // A blocked WebSocket interface (#1208, #1352) is shown in the cockpit banner and
      // is not retried on its own (the close says automatic_retry: false): the banner's
      // Reconnect opens one new connection. Every other close keeps the bounded backoff.
      if (announceWebSocketClose(event.code, event.reason)) {
        blockedRef.current = true;
        return;
      }
      reconnectRef.current = setTimeout(connect, backoffRef.current);
      backoffRef.current = Math.min(backoffRef.current * 2, WS_BACKOFF_MAX_MS);
    };

    ws.onerror = () => {
      if (wsRef.current !== ws) return;
      clearResponseTimeout();
      clearStreamingMessage();
      setAgentBusy(false);
      if (connectTimeoutRef.current) {
        clearTimeout(connectTimeoutRef.current);
        connectTimeoutRef.current = null;
      }
      if (useChatStore.getState().connectionStatus === "connecting") {
        setConnectionStatus("error");
      }
      setConnectionStatus("error");
      ws.close();
    };
  }, [addMessage, appendAssistantDelta, clearResponseTimeout, clearStreamingMessage, fallbackPendingOnboardingSkip, markSessionContinuity, reconcileFinalAnswer, settleOnboardingSkip, setSessionId, setConnectionStatus, setAgentBusy, setAmbientState, setChatPanelOpen]);

  const skipOnboarding = useCallback(async () => {
    const socket = wsRef.current;
    if (socket && socket.readyState === WebSocket.OPEN) {
      settleOnboardingSkip(false);
      const acknowledgement = new Promise<boolean>((resolve) => {
        onboardingSkipResolverRef.current = resolve;
      });
      onboardingSkipTimeoutRef.current = setTimeout(() => {
        fallbackPendingOnboardingSkip();
      }, ONBOARDING_SKIP_ACK_TIMEOUT_MS);
      try {
        socket.send(JSON.stringify({ type: "skip_onboarding" }));
        return acknowledgement;
      } catch {
        settleOnboardingSkip(false);
        // Fall through to the authenticated REST path when the live socket
        // closes between the readiness check and send. The REST response is
        // the durable acknowledgement for this fallback.
      }
    }
    // Onboarding must remain actionable while the live link reconnects. The
    // REST endpoint is authenticated and updates the same durable profile.
    return useChatStore.getState().skipOnboarding();
  }, [fallbackPendingOnboardingSkip, settleOnboardingSkip]);

  const sendMessage = useCallback(
    async (message: string, uiContext?: ChatUIContext) => {
      const sessionId = useChatStore.getState().sessionId;
      if (useChatStore.getState().connectionStatus !== "connected") {
        return sendRestMessage(message, sessionId, uiContext);
      }
      if (sendSocketMessage(message, sessionId, true, "message", uiContext)) {
        return true;
      }

      return sendRestMessage(message, sessionId, uiContext);
    },
    [sendRestMessage, sendSocketMessage]
  );

  useEffect(() => {
    const handleApprovalResume = (payload: { sessionId?: string | null; message?: string }) => {
      if (!payload?.message) return;
      const fallbackSessionId = useChatStore.getState().sessionId;
      const ok = sendSocketMessageRef.current(
        payload.message,
        payload.sessionId ?? fallbackSessionId,
        false,
        "resume_message"
      );
      if (!ok) {
        pendingResumeRef.current = {
          sessionId: payload.sessionId ?? fallbackSessionId,
          message: payload.message,
        };
      }
    };

    const handleInterfaceRetry = (event: Event) => {
      if ((event as CustomEvent<string>).detail !== "seraph.websocket.v1" || !blockedRef.current) return;
      if (wsRef.current) return;
      blockedRef.current = false;
      backoffRef.current = WS_RECONNECT_DELAY_MS;
      connect();
    };

    appEventBus.on("approval-resume", handleApprovalResume);
    window.addEventListener(INTERFACE_DOMAIN_RETRY_EVENT, handleInterfaceRetry);
    connect();
    return () => {
      appEventBus.off("approval-resume", handleApprovalResume);
      window.removeEventListener(INTERFACE_DOMAIN_RETRY_EVENT, handleInterfaceRetry);
      if (pingRef.current) clearInterval(pingRef.current);
      if (reconnectRef.current) clearTimeout(reconnectRef.current);
      if (connectTimeoutRef.current) clearTimeout(connectTimeoutRef.current);
      clearResponseTimeout();
      const ws = wsRef.current;
      wsRef.current = null;
      settleOnboardingSkip(false);
      ws?.close();
    };
  }, [connect, settleOnboardingSkip]);

  return { sendMessage, skipOnboarding };
}
