import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import "@testing-library/jest-dom/vitest";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type {
  WorkBoardAttempt,
  WorkBoardEventPage,
  WorkBoardTask,
  WorkBoardTaskDetail,
  WorkBoardTaskPage,
} from "../../types";
import { WorkBoardPanel } from "./WorkBoardPanel";
import { TASK_TYPES_RESPONSE, isTaskTypesUrl } from "./__fixtures__/taskTypes";

function response(payload: unknown, ok = true, status = ok ? 200 : 500) {
  return {
    ok,
    status,
    json: async () => payload,
  };
}

// #1368: the board's task forms open from the one New task menu.
async function chooseNewTask(label: string) {
  fireEvent.click(await screen.findByRole("button", { name: "New task" }));
  fireEvent.click(await screen.findByRole("menuitem", { name: label }));
}

const EMPTY_ATTEMPTS: WorkBoardAttempt[] = [];

function task(overrides: Partial<WorkBoardTask> = {}): WorkBoardTask {
  return {
    task_id: "task-1",
    creation_sequence: 1,
    owner_principal_id: "operator:one",
    owner_session_id: "operator-session-1",
    origin_session_id: "operator-session-1",
    origin_thread_id: null,
    goal_id: "goal-1",
    goal_revision: 3,
    title: "Bounded task",
    body: "A safe task description",
    capability_id: "goal-snapshot-to-file",
    typed_input_ref: "workspace-json:inputs/task.json",
    typed_input_digest: "a".repeat(64),
    executor_id: "executor-local",
    assignee_id: "operator:one",
    priority: 50,
    idempotency_scope: "task",
    idempotency_key: "task-1-key",
    scheduled_at: null,
    status: "todo",
    block_kind: null,
    block_reason: null,
    block_source_status: null,
    cancel_requested_at: null,
    requires_review: false,
    reviewer_id: null,
    dependency_count: 0,
    completed_dependency_count: 0,
    dispatch_rank: null,
    dispatch_wait_reason: null,
    recovery_action: null,
    readback_status: "not_started",
    verification_status: "not_started",
    task_revision: 3,
    result_refs: [],
    artifact_refs: [],
    latest_attempt: null,
    created_at: "2026-09-23T10:00:00Z",
    updated_at: "2026-09-23T10:00:00Z",
    completed_at: null,
    archived_at: null,
    ...overrides,
  };
}

function detail(taskValue: WorkBoardTask, overrides: Partial<WorkBoardTaskDetail> = {}): WorkBoardTaskDetail {
  return {
    task: taskValue,
    attempts: EMPTY_ATTEMPTS,
    parents: [],
    children: [],
    comments: [],
    events: [],
    revision: taskValue.task_revision,
    ...overrides,
  };
}

function page(tasks: WorkBoardTask[], lastEventId = 7): WorkBoardTaskPage {
  return { tasks, next_after: null, last_event_id: lastEventId };
}

function events(lastEventId = 7): WorkBoardEventPage {
  return { events: [], last_event_id: lastEventId, gap: false };
}

function boardEvent(eventId: number): WorkBoardEventPage["events"][number] {
  return {
    event_id: eventId,
    task_id: "task-1",
    kind: "task_updated",
    metadata: { status: "ready" },
    created_at: "2026-09-23T10:00:01Z",
  };
}

function endedAttempt(overrides: Partial<WorkBoardAttempt> = {}): WorkBoardAttempt {
  return {
    attempt_id: "attempt-1",
    task_id: "task-1",
    workflow_run_id: "workflow-run-1",
    task_revision_at_claim: 3,
    lease_owner: null,
    cancel_requested_at: null,
    lease_expires_at: null,
    heartbeat_at: null,
    fencing_token: 1,
    executor_id: "executor-local",
    started_at: "2026-09-23T10:00:00Z",
    ended_at: "2026-09-23T10:00:01Z",
    outcome: "transient",
    receipt_refs: [{ status: "no_external_effect", reason_code: "no_external_effect" }],
    readback_status: "not_applicable",
    verification_status: "failed",
    created_at: "2026-09-23T10:00:00Z",
    updated_at: "2026-09-23T10:00:01Z",
    ...overrides,
  };
}

function limits(goalRevision = 3) {
  return {
    goal_id: "goal-1",
    goal_revision: goalRevision,
    effective_max_runtime_seconds: 300,
    default_max_runtime_seconds: 300,
    hard_max_runtime_seconds: 900,
    attempt_limit: 2,
    limit_source: "default" as const,
  };
}

function guardianInboxCandidate(overrides: Record<string, unknown> = {}) {
  return {
    id: "disposition-12345678",
    revision: 4,
    state: "accepted",
    source_kind: "source_packet",
    source_id: "packet-1",
    title: "Watched source changed",
    summary: "A verified dossier is ready",
    why_now: "The source changed",
    goal_id: "goal-1",
    goal_revision: 3,
    watch_id: "watch-1",
    plan_revision: 2,
    task_id: "task-1",
    expires_at: "2026-10-07T12:00:00Z",
    evidence_refs: [],
    allowed_actions: [],
    ...overrides,
  };
}

function taskResponse(
  fetchMock: ReturnType<typeof vi.fn>,
  currentTask: WorkBoardTask,
  eventCursor = 7,
  currentDetail = detail(currentTask),
) {
  fetchMock.mockImplementation((input: RequestInfo | URL) => {
    const url = String(input);
    if (isTaskTypesUrl(url)) return Promise.resolve(response(TASK_TYPES_RESPONSE));
    if (url.includes("/api/work-board/tasks?") && !url.match(/\/tasks\/[^?]+/)) {
      return Promise.resolve(response(page([currentTask], eventCursor)));
    }
    if (url.includes("/api/work-board/events")) return Promise.resolve(response(events(eventCursor)));
    if (url.endsWith("/api/goals/tree")) return Promise.resolve(response([]));
    if (url.includes("/api/work-board/goals/goal-1/execution-limits")) {
      return Promise.resolve(response(limits(currentTask.goal_revision)));
    }
    if (url.includes(`/api/work-board/tasks/${currentTask.task_id}`)) {
      return Promise.resolve(response(currentDetail));
    }
    return Promise.resolve(response({}));
  });
}

class TestBoardSocket {
  static instances: TestBoardSocket[] = [];

  readonly url: string;
  readyState = 0;
  onopen: (() => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onerror: (() => void) | null = null;

  constructor(url: string) {
    this.url = url;
    TestBoardSocket.instances.push(this);
  }

  open() {
    this.readyState = 1;
    this.onopen?.();
  }

  close(code = 1000, reason = "") {
    this.readyState = 3;
    this.onclose?.({ code, reason } as CloseEvent);
  }

  send(payload: unknown) {
    this.onmessage?.({ data: JSON.stringify(payload) } as MessageEvent);
  }
}

describe("WorkBoardPanel", () => {
  const fetchMock = vi.fn();

  beforeEach(() => {
    TestBoardSocket.instances = [];
    vi.stubGlobal("fetch", fetchMock);
    vi.stubGlobal("WebSocket", TestBoardSocket);
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("keeps one research inspector across refreshed detail reconciliation", async () => {
    const currentTask = task({ capability_id: "work.research-dossier.v1", status: "done" });
    taskResponse(fetchMock, currentTask);
    const errors = vi.spyOn(console, "error").mockImplementation(() => {});
    const props = { ownerPrincipalId: "operator:one", ownerSessionId: "operator-session-1" };
    const mounted = render(<WorkBoardPanel {...props} />);
    fireEvent.click(await screen.findByRole("button", { name: "Open task Bounded task" }));
    await screen.findByRole("region", { name: "Research dossier inspector" });
    for (let revision = 0; revision < 3; revision++) {
      mounted.rerender(<WorkBoardPanel {...props} focusTaskId="task-1" onFocusTaskHandled={() => {}} />);
      fireEvent.click(screen.getByRole("button", { name: "Refresh board" }));
      await waitFor(() => expect(screen.getAllByRole("region", { name: "Research dossier inspector" })).toHaveLength(1));
    }
    expect(errors.mock.calls.some((args) => args.some((value) => String(value).includes("same key")))).toBe(false);
    expect(screen.getAllByRole("button", { name: "Refresh research" })).toHaveLength(1);
  });

  it("closes only the verified channel review Task on source denial and rejects late detail", async () => {
    const currentTask = task();
    taskResponse(fetchMock, currentTask);
    const props = { ownerPrincipalId: "operator:one", ownerSessionId: "operator-session-1" };
    const mounted = render(<WorkBoardPanel {...props} focusTaskId="task-1" />);
    await screen.findByRole("region", { name: "Task details for Bounded task" });
    mounted.rerender(<WorkBoardPanel {...props} discardFocusedTaskId="other-task" />);
    expect(screen.getByRole("region", { name: "Task details for Bounded task" })).toBeInTheDocument();
    mounted.rerender(<WorkBoardPanel {...props} discardFocusedTaskId="task-1" />);
    await waitFor(() => expect(screen.queryByRole("region", { name: "Task details for Bounded task" })).not.toBeInTheDocument());
    let resolveDetail: ((value: unknown) => void) | undefined;
    fetchMock.mockImplementation((input: RequestInfo | URL) => String(input).endsWith("/tasks/task-1")
      ? new Promise(resolve => { resolveDetail = resolve; }) : Promise.resolve(response({})));
    mounted.rerender(<WorkBoardPanel {...props} focusTaskId="task-1" discardFocusedTaskId={null} />);
    await waitFor(() => expect(resolveDetail).toBeDefined());
    mounted.rerender(<WorkBoardPanel {...props} discardFocusedTaskId="task-1" />);
    await act(async () => resolveDetail?.(response(detail(currentTask))));
    expect(screen.queryByRole("region", { name: "Task details for Bounded task" })).not.toBeInTheDocument();
  });

  it("returns recovered history to its exact origin while all effect controls stay readonly", async () => {
    const currentTask = task({ ownership_access: "recovered_read_only", status: "blocked", recovery_action: "reconcile_external_effect", block_kind: "unknown_effect" });
    taskResponse(fetchMock, currentTask);
    const returnContext = vi.fn(); const goal = vi.fn(); const thread = vi.fn();
    render(<WorkBoardPanel focusTaskId="task-1" ownerPrincipalId="operator:one" ownerSessionId="operator-session-1" attentionContext={{ taskId: "task-1", origin: "inbox", goalId: "goal-1", threadId: "thread-1" }} onReturnAttention={returnContext} onOpenAttentionGoal={goal} onOpenAttentionThread={thread} />);
    const returnButton = await screen.findByRole("button", { name: "Return to Inbox decision" });
    fireEvent.click(screen.getByRole("button", { name: "Open originating goal" })); expect(goal).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByRole("button", { name: "Open originating thread" })); expect(thread).toHaveBeenCalledOnce();
    expect(screen.queryByRole("button", { name: "Reconcile recorded GitHub effect" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Approve exact action" })).not.toBeInTheDocument();
    fireEvent.click(returnButton); expect(returnContext).toHaveBeenCalledOnce();
    expect(fetchMock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
  });

  it("carries the server snapshot cursor to the authenticated socket and reconnects from a fresh snapshot", async () => {
    const currentTask = task({ status: "ready", dispatch_rank: 1 });
    taskResponse(fetchMock, currentTask, 42);

    render(<WorkBoardPanel />);
    await waitFor(() => expect(TestBoardSocket.instances).toHaveLength(1));
    const first = TestBoardSocket.instances[0];
    expect(first?.url).toContain("/ws/work-board/events?after=42");
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/events?after=42"))).toBe(true);

    vi.useFakeTimers();
    act(() => first?.close(1006, "network reset"));
    await act(async () => {
      vi.advanceTimersByTime(3_000);
      await Promise.resolve();
      await Promise.resolve();
    });
    await vi.waitFor(() => expect(TestBoardSocket.instances).toHaveLength(2), { timeout: 1_000 });

    expect(TestBoardSocket.instances[1]?.url).toContain("/ws/work-board/events?after=42");
    const reconnectCalls = fetchMock.mock.calls
      .map(([input]) => String(input))
      .filter((url) => url.includes("/api/work-board/tasks?") || url.includes("/api/work-board/events?after=42"));
    expect(reconnectCalls.slice(-2)).toEqual([
      expect.stringContaining("/api/work-board/tasks?"),
      expect.stringContaining("/api/work-board/events?after=42"),
    ]);
  });

  it("waits for the operator's Reconnect after a blocked-interface close instead of a timed retry (#1352)", async () => {
    const currentTask = task({ status: "ready", dispatch_rank: 1 });
    taskResponse(fetchMock, currentTask, 42);
    const { INTERFACE_DOMAIN_BLOCKED_EVENT, requestInterfaceDomainRetry } = await import("../../lib/interfaceDomainBlock");
    const announced: string[] = [];
    const onBlock = (event: Event) => announced.push((event as CustomEvent<{ domain: string }>).detail.domain);
    window.addEventListener(INTERFACE_DOMAIN_BLOCKED_EVENT, onBlock);
    try {
      render(<WorkBoardPanel />);
      await waitFor(() => expect(TestBoardSocket.instances).toHaveLength(1));
      vi.useFakeTimers();
      act(() => TestBoardSocket.instances[0]?.close(1013, "interface_blocked"));
      await act(async () => {
        vi.advanceTimersByTime(10 * 60_000);
        await Promise.resolve();
      });
      expect(TestBoardSocket.instances).toHaveLength(1);
      expect(announced).toEqual(["seraph.websocket.v1"]);
      vi.useRealTimers();
      // The banner's Reconnect (or Dismiss) reconnects once, from a fresh snapshot.
      act(() => requestInterfaceDomainRetry("seraph.websocket.v1"));
      await waitFor(() => expect(TestBoardSocket.instances).toHaveLength(2));
      expect(TestBoardSocket.instances[1]?.url).toContain("/ws/work-board/events?after=42");
    } finally {
      window.removeEventListener(INTERFACE_DOMAIN_BLOCKED_EVENT, onBlock);
    }
  });

  it("takes a fresh snapshot when a live event detail cannot be read", async () => {
    const currentTask = task({ status: "ready" });
    let taskListCalls = 0;
    let eventCalls = 0;
    let detailCalls = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/work-board/tasks?") && !url.match(/\/tasks\/[^?]+/)) {
        taskListCalls += 1;
        return Promise.resolve(response(page([currentTask], taskListCalls === 1 ? 42 : 43)));
      }
      if (url.includes("/api/work-board/events?after=42")) {
        eventCalls += 1;
        return Promise.resolve(response(eventCalls === 1
          ? events(42)
          : { events: [boardEvent(43)], last_event_id: 43, gap: false }));
      }
      if (url.includes("/api/work-board/events?after=43")) return Promise.resolve(response(events(43)));
      if (url.endsWith("/api/goals/tree")) return Promise.resolve(response([]));
      if (url.includes("/api/work-board/tasks/task-1")) {
        detailCalls += 1;
        if (detailCalls === 1) return Promise.resolve(response({ detail: { code: "workspace_unavailable" } }, false, 503));
        return Promise.resolve(response(detail(currentTask)));
      }
      return Promise.resolve(response({}));
    });

    render(<WorkBoardPanel />);
    await waitFor(() => expect(TestBoardSocket.instances).toHaveLength(1));
    act(() => TestBoardSocket.instances[0]?.send(boardEvent(43)));

    await waitFor(() => expect(TestBoardSocket.instances).toHaveLength(2));
    expect(taskListCalls).toBeGreaterThanOrEqual(2);
    expect(TestBoardSocket.instances[1]?.url).toContain("/ws/work-board/events?after=43");
  });

  it("replays ordered REST events when WebSocket notifications arrive out of order", async () => {
    const taskA = task({ task_id: "task-a", title: "Task A before" });
    const taskB = task({ task_id: "task-b", creation_sequence: 2, title: "Task B before" });
    const updatedA = { ...taskA, title: "Task A refreshed", task_revision: 4 };
    const updatedB = { ...taskB, title: "Task B refreshed", task_revision: 4 };
    let eventDeltaCalls = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/work-board/tasks?") && !url.match(/\/tasks\/[^?]+/)) return Promise.resolve(response(page([taskA, taskB], 42)));
      if (url.includes("/api/work-board/events?after=42")) {
        eventDeltaCalls += 1;
        return Promise.resolve(response(eventDeltaCalls === 1
          ? events(42)
          : { events: [{ ...boardEvent(43), task_id: "task-a" }, { ...boardEvent(44), task_id: "task-b" }], last_event_id: 44, gap: false }));
      }
      if (url.endsWith("/api/goals/tree")) return Promise.resolve(response([]));
      if (url.endsWith("/api/work-board/tasks/task-a")) return Promise.resolve(response(detail(updatedA)));
      if (url.endsWith("/api/work-board/tasks/task-b")) return Promise.resolve(response(detail(updatedB)));
      return Promise.resolve(response({}));
    });

    render(<WorkBoardPanel />);
    await waitFor(() => expect(TestBoardSocket.instances).toHaveLength(1));
    act(() => {
      TestBoardSocket.instances[0]?.send({ ...boardEvent(44), task_id: "task-b" });
      TestBoardSocket.instances[0]?.send({ ...boardEvent(43), task_id: "task-a" });
    });

    expect(await screen.findByText("Task A refreshed")).toBeInTheDocument();
    expect(await screen.findByText("Task B refreshed")).toBeInTheDocument();
    expect(fetchMock.mock.calls.some(([input]) => String(input).endsWith("/api/work-board/tasks/task-a"))).toBe(true);
    expect(fetchMock.mock.calls.some(([input]) => String(input).endsWith("/api/work-board/tasks/task-b"))).toBe(true);
  });

  it("refreshes a task for a late lower event instead of skipping its update", async () => {
    const taskA = task({ task_id: "task-a", title: "Task A before" });
    const taskB = task({ task_id: "task-b", creation_sequence: 2, title: "Task B before" });
    const updatedA = { ...taskA, title: "Task A refreshed after the late event", task_revision: 4 };
    const updatedB = { ...taskB, title: "Task B refreshed first", task_revision: 4 };
    let eventDeltaCalls = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/work-board/tasks?") && !url.match(/\/tasks\/[^?]+/)) return Promise.resolve(response(page([taskA, taskB], 42)));
      if (url.includes("/api/work-board/events?after=42")) {
        eventDeltaCalls += 1;
        return Promise.resolve(response(eventDeltaCalls === 1
          ? { events: [{ ...boardEvent(44), task_id: "task-b" }], last_event_id: 44, gap: false }
          : events(42)));
      }
      if (url.endsWith("/api/goals/tree")) return Promise.resolve(response([]));
      if (url.endsWith("/api/work-board/tasks/task-a")) return Promise.resolve(response(detail(updatedA)));
      if (url.endsWith("/api/work-board/tasks/task-b")) return Promise.resolve(response(detail(updatedB)));
      return Promise.resolve(response({}));
    });

    render(<WorkBoardPanel />);
    await waitFor(() => expect(TestBoardSocket.instances).toHaveLength(1));
    act(() => {
      TestBoardSocket.instances[0]?.send({ ...boardEvent(44), task_id: "task-b" });
      TestBoardSocket.instances[0]?.send({ ...boardEvent(43), task_id: "task-a" });
    });

    expect(await screen.findByText("Task B refreshed first")).toBeInTheDocument();
    expect(await screen.findByText("Task A refreshed after the late event")).toBeInTheDocument();
    expect(fetchMock.mock.calls.some(([input]) => String(input).endsWith("/api/work-board/tasks/task-a"))).toBe(true);
  });

  it("keeps a remounted board generation from applying a late snapshot or cursor", async () => {
    const staleTask = task({ title: "Stale first generation" });
    const currentTask = task({ title: "Current remounted generation" });
    let taskPageCalls = 0;
    let resolveStaleSnapshot: ((value: ReturnType<typeof response>) => void) | null = null;
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/work-board/tasks?") && !url.match(/\/tasks\/[^?]+/)) {
        taskPageCalls += 1;
        if (taskPageCalls === 1) {
          return new Promise<ReturnType<typeof response>>((resolve) => { resolveStaleSnapshot = resolve; });
        }
        return Promise.resolve(response(page([currentTask], 20)));
      }
      if (url.includes("/api/work-board/events?after=20")) return Promise.resolve(response(events(20)));
      if (url.includes("/api/work-board/events?after=99")) throw new Error("stale generation advanced the cursor");
      if (url.includes("/api/work-board/events")) return Promise.resolve(response(events(20)));
      if (url.endsWith("/api/goals/tree")) return Promise.resolve(response([]));
      return Promise.resolve(response({}));
    });

    const firstMount = render(<WorkBoardPanel />);
    await waitFor(() => expect(resolveStaleSnapshot).not.toBeNull());
    firstMount.unmount();

    render(<WorkBoardPanel />);
    expect(await screen.findByText("Current remounted generation")).toBeInTheDocument();
    await act(async () => { resolveStaleSnapshot?.(response(page([staleTask], 99))); });

    expect(screen.queryByText("Stale first generation")).not.toBeInTheDocument();
    expect(TestBoardSocket.instances).toHaveLength(1);
    expect(TestBoardSocket.instances[0]?.url).toContain("/ws/work-board/events?after=20");
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/events?after=99"))).toBe(false);
  });

  it("reconnects from a fresh snapshot when the REST event feed trails a WebSocket event", async () => {
    const currentTask = task({ status: "ready" });
    let taskListCalls = 0;
    let event42Calls = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/work-board/tasks?") && !url.match(/\/tasks\/[^?]+/)) {
        taskListCalls += 1;
        return Promise.resolve(response(page([currentTask], taskListCalls === 1 ? 42 : 43)));
      }
      if (url.includes("/api/work-board/events?after=42")) {
        event42Calls += 1;
        return Promise.resolve(response(event42Calls === 1
          ? events(42)
          : { events: [boardEvent(43)], last_event_id: 43, gap: false }));
      }
      if (url.includes("/api/work-board/events?after=43")) return Promise.resolve(response(events(43)));
      if (url.endsWith("/api/goals/tree")) return Promise.resolve(response([]));
      return Promise.resolve(response({}));
    });

    render(<WorkBoardPanel />);
    await waitFor(() => expect(TestBoardSocket.instances).toHaveLength(1));
    act(() => TestBoardSocket.instances[0]?.send(boardEvent(44)));

    await waitFor(() => expect(TestBoardSocket.instances).toHaveLength(2));
    expect(taskListCalls).toBeGreaterThanOrEqual(2);
    expect(TestBoardSocket.instances[1]?.url).toContain("/ws/work-board/events?after=43");
  });

  it("lets a new socket generation reconcile after an old detail request is aborted", async () => {
    const original = task({ status: "ready", title: "Before reconnect" });
    const updated = { ...original, title: "Updated after reconnect", task_revision: 4 };
    let taskListCalls = 0;
    let event42Calls = 0;
    let detailCalls = 0;
    const pendingRequest: { signal: AbortSignal | null } = { signal: null };
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/api/work-board/tasks?") && !url.match(/\/tasks\/[^?]+/)) {
        taskListCalls += 1;
        return Promise.resolve(response(page([taskListCalls === 1 ? original : updated], taskListCalls === 1 ? 42 : 43)));
      }
      if (url.includes("/api/work-board/events?after=42")) {
        event42Calls += 1;
        return Promise.resolve(response(event42Calls === 1
          ? events(42)
          : { events: [boardEvent(43)], last_event_id: 43, gap: false }));
      }
      if (url.includes("/api/work-board/events?after=43")) {
        if (taskListCalls === 2) return Promise.resolve(response(events(43)));
        return Promise.resolve(response({ events: [boardEvent(44)], last_event_id: 44, gap: false }));
      }
      if (url.endsWith("/api/goals/tree")) return Promise.resolve(response([]));
      if (url.endsWith("/api/work-board/tasks/task-1")) {
        detailCalls += 1;
        if (detailCalls === 1) {
          pendingRequest.signal = init?.signal ?? null;
          return new Promise((_resolve, reject) => {
            pendingRequest.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")), { once: true });
          });
        }
        return Promise.resolve(response(detail(updated)));
      }
      return Promise.resolve(response({}));
    });

    render(<WorkBoardPanel />);
    await waitFor(() => expect(TestBoardSocket.instances).toHaveLength(1));
    act(() => TestBoardSocket.instances[0]?.send(boardEvent(43)));
    await waitFor(() => expect(pendingRequest.signal).not.toBeNull());

    vi.useFakeTimers();
    act(() => TestBoardSocket.instances[0]?.close(1006, "network reset"));
    await act(async () => {
      vi.advanceTimersByTime(3_000);
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(TestBoardSocket.instances).toHaveLength(2);
    expect(pendingRequest.signal?.aborted).toBe(true);

    act(() => TestBoardSocket.instances[1]?.send(boardEvent(44)));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText("Updated after reconnect")).toBeInTheDocument();
    vi.useRealTimers();
  });

  it("rejects illegal drag requests that would force Running or Done", async () => {
    const triageTask = task({ status: "triage", title: "Rough idea", capability_id: null, typed_input_ref: null, typed_input_digest: null });
    const doneTask = task({ task_id: "task-done", creation_sequence: 2, status: "done", title: "Finished task" });
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/work-board/tasks?") && !url.match(/\/tasks\/[^?]+/)) return Promise.resolve(response(page([triageTask, doneTask])));
      if (url.includes("/api/work-board/events")) return Promise.resolve(response(events()));
      if (url.endsWith("/api/goals/tree")) return Promise.resolve(response([]));
      return Promise.resolve(response({}));
    });

    render(<WorkBoardPanel />);
    await screen.findByText("Rough idea");
    const triageCard = within(screen.getByRole("region", { name: "Triage column" })).getByRole("listitem");
    fireEvent.dragStart(triageCard, { dataTransfer: { setData: vi.fn(), getData: vi.fn(() => "task-1"), effectAllowed: "move" } });
    fireEvent.drop(screen.getByRole("region", { name: "Running column" }), { dataTransfer: { getData: () => "task-1" } });
    await waitFor(() => expect(screen.getAllByRole("alert").some((alert) => alert.textContent?.includes("directly to Running"))).toBe(true));
    await waitFor(() => expect(screen.getAllByRole("alert").find((alert) => alert.textContent?.includes("directly to Running"))).toHaveTextContent(/board was refreshed from the server/i));
    fireEvent.drop(screen.getByRole("region", { name: "Done column" }), { dataTransfer: { getData: () => "task-1" } });

    expect(fetchMock.mock.calls.some(([, init]) => (init as RequestInit | undefined)?.method === "POST")).toBe(false);
    await waitFor(() => expect(screen.getAllByRole("alert").some((alert) => alert.textContent?.includes("directly to Done"))).toBe(true));
    await waitFor(() => expect(screen.getAllByRole("alert").find((alert) => alert.textContent?.includes("directly to Done"))).toHaveTextContent(/board was refreshed from the server/i));
    await waitFor(() => expect(fetchMock.mock.calls.filter(([input]) => String(input).includes("/api/work-board/tasks?")).length).toBeGreaterThanOrEqual(2));
  });

  it("promotes an eligible Triage card through the backend when dropped in Todo", async () => {
    const triage = task({ status: "triage", title: "Ready to specify" });
    const promoted = { ...triage, status: "todo" as const, task_revision: 4 };
    let taskListCalls = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/api/work-board/tasks?") && !url.match(/\/tasks\/[^?]+/)) {
        taskListCalls += 1;
        return Promise.resolve(response(page([taskListCalls === 1 ? triage : promoted], taskListCalls === 1 ? 42 : 43)));
      }
      if (url.includes("/api/work-board/events?after=42")) return Promise.resolve(response(events(42)));
      if (url.includes("/api/work-board/events?after=43")) return Promise.resolve(response(events(43)));
      if (url.endsWith("/api/goals/tree")) return Promise.resolve(response([]));
      if (url.includes("/api/work-board/goals/goal-1/execution-limits")) return Promise.resolve(response(limits()));
      if (url.includes("/api/work-board/tasks/task-1/actions") && init?.method === "POST") {
        return Promise.resolve(response({ task: promoted }));
      }
      if (url.endsWith("/api/work-board/tasks/task-1")) return Promise.resolve(response(detail(taskListCalls === 1 ? triage : promoted)));
      return Promise.resolve(response({}));
    });

    render(<WorkBoardPanel />);
    const triageCard = within(await screen.findByRole("region", { name: "Triage column" })).getByRole("listitem");
    fireEvent.click(screen.getByRole("button", { name: "Open task Ready to specify" }));
    fireEvent.click(await screen.findByLabelText(/I acknowledge the server-derived runtime limit/));
    fireEvent.dragStart(triageCard, { dataTransfer: { setData: vi.fn(), getData: vi.fn(() => "task-1"), effectAllowed: "move" } });
    fireEvent.drop(screen.getByRole("region", { name: "Todo column" }), { dataTransfer: { getData: () => "task-1" } });

    await waitFor(() => expect(fetchMock.mock.calls.some(([, init]) => {
      const body = JSON.parse(String((init as RequestInit | undefined)?.body ?? "{}")) as Record<string, unknown>;
      return (init as RequestInit | undefined)?.method === "POST" && body.action === "promote" && body.expected_revision === 3;
    })).toBe(true));
    expect(await screen.findByRole("region", { name: "Todo column" })).toHaveTextContent("Ready to specify");
  });

  it("shows archived tasks when the Archived status filter is selected", async () => {
    const archived = task({ status: "archived", title: "Old completed task" });
    taskResponse(fetchMock, archived);

    render(<WorkBoardPanel />);
    fireEvent.change(await screen.findByLabelText("Status filter"), { target: { value: "archived" } });

    expect(await screen.findByRole("region", { name: "Archived tasks" })).toHaveTextContent("Old completed task");
  });

  it("keeps task B selected when task A comment refresh resolves late", async () => {
    const taskA = task({ task_id: "task-a", title: "Task A" });
    const taskB = task({ task_id: "task-b", creation_sequence: 2, title: "Task B" });
    let taskADetailCalls = 0;
    let resolveLateA: ((value: ReturnType<typeof response>) => void) | null = null;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/api/work-board/tasks?") && !url.match(/\/tasks\/[^?]+/)) return Promise.resolve(response(page([taskA, taskB])));
      if (url.includes("/api/work-board/events")) return Promise.resolve(response(events()));
      if (url.endsWith("/api/goals/tree")) return Promise.resolve(response([]));
      if (url.endsWith("/api/work-board/tasks/task-a/comments") && init?.method === "POST") return Promise.resolve(response({ comment: {} }));
      if (url.endsWith("/api/work-board/tasks/task-a")) {
        taskADetailCalls += 1;
        if (taskADetailCalls === 2) {
          return new Promise<ReturnType<typeof response>>((resolve) => { resolveLateA = resolve; });
        }
        return Promise.resolve(response(detail(taskA)));
      }
      if (url.endsWith("/api/work-board/tasks/task-b")) return Promise.resolve(response(detail(taskB)));
      return Promise.resolve(response({}));
    });

    render(<WorkBoardPanel ownerPrincipalId="operator:one" ownerSessionId="operator-session-1" />);
    fireEvent.click(await screen.findByRole("button", { name: "Open task Task A" }));
    const comment = await screen.findByLabelText("Comment");
    fireEvent.change(comment, { target: { value: "refresh after posting" } });
    fireEvent.click(screen.getByRole("button", { name: "Add comment" }));
    await waitFor(() => expect(resolveLateA).not.toBeNull());

    fireEvent.click(screen.getByRole("button", { name: "Open task Task B" }));
    const taskDetails = screen.getByRole("region", { name: "Task details for Task B" });
    expect(await within(taskDetails).findByText("Task B")).toBeInTheDocument();
    await act(async () => { resolveLateA?.(response(detail({ ...taskA, title: "Stale Task A response", task_revision: 99 }))); });
    expect(within(taskDetails).getByText("Task B")).toBeInTheDocument();
    expect(screen.queryByText("Stale Task A response")).not.toBeInTheDocument();
  });

  it("does not surface a late proposal response after switching cards", async () => {
    const taskA = task({ task_id: "task-a", title: "Task A", status: "todo" });
    const taskB = task({ task_id: "task-b", creation_sequence: 2, title: "Task B", status: "todo" });
    let resolveProposal: ((value: ReturnType<typeof response>) => void) | null = null;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/api/work-board/tasks?") && !url.match(/\/tasks\/[^?]+/)) {
        return Promise.resolve(response(page([taskA, taskB])));
      }
      if (url.includes("/api/work-board/events")) return Promise.resolve(response(events()));
      if (url.endsWith("/api/goals/tree")) return Promise.resolve(response([]));
      if (url.includes("/api/work-board/goals/goal-1/execution-limits")) return Promise.resolve(response(limits()));
      if (url.endsWith("/api/work-board/tasks/task-a/proposals")
        || url.endsWith("/api/work-board/tasks/task-b/proposals")) {
        return Promise.resolve(response({ proposals: [] }));
      }
      if (url.endsWith("/api/work-board/tasks/task-a/decompose") && init?.method === "POST") {
        return new Promise<ReturnType<typeof response>>((resolve) => { resolveProposal = resolve; });
      }
      if (url.endsWith("/api/work-board/tasks/task-a")) return Promise.resolve(response(detail(taskA)));
      if (url.endsWith("/api/work-board/tasks/task-b")) return Promise.resolve(response(detail(taskB)));
      return Promise.resolve(response({}));
    });

    render(<WorkBoardPanel ownerPrincipalId="operator:one" ownerSessionId="operator-session-1" />);
    fireEvent.click(await screen.findByRole("button", { name: "Open task Task A" }));
    fireEvent.click(await screen.findByRole("button", { name: "Decompose for review" }));
    await waitFor(() => expect(resolveProposal).not.toBeNull());

    fireEvent.click(screen.getByRole("button", { name: "Open task Task B" }));
    expect(await screen.findByRole("region", { name: "Task details for Task B" })).toBeInTheDocument();
    await act(async () => {
      resolveProposal?.(response({
        kind: "decompose",
        proposal_id: "late-proposal",
        proposal_revision: 1,
        parent_task_id: taskA.task_id,
        parent_revision: taskA.task_revision,
        proposal_digest: "d".repeat(64),
        expires_at: "2099-01-03T00:00:00Z",
        proposed_tasks: [],
        proposed_links: [],
        estimated_cost: "0 local units",
        blocked_reason: null,
        status: "proposed",
        capability_id: "work-board-proposal",
        capability_version: "1",
      }));
      await Promise.resolve();
    });
    expect(screen.queryByRole("region", { name: "Triage proposal preview" })).not.toBeInTheDocument();
    expect(screen.queryByText("late-proposal")).not.toBeInTheDocument();
  });

  it("does not let late proposal hydration overwrite a newer POST preview", async () => {
    const taskA = task({ task_id: "task-a", title: "Task A", status: "todo" });
    let resolveHydration: ((value: ReturnType<typeof response>) => void) | null = null;
    let resolveProposal: ((value: ReturnType<typeof response>) => void) | null = null;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/api/work-board/tasks?") && !url.match(/\/tasks\/[^?]+/)) return Promise.resolve(response(page([taskA])));
      if (url.includes("/api/work-board/events")) return Promise.resolve(response(events()));
      if (url.endsWith("/api/goals/tree")) return Promise.resolve(response([]));
      if (url.includes("/api/work-board/goals/goal-1/execution-limits")) return Promise.resolve(response(limits()));
      if (url.endsWith("/api/work-board/tasks/task-a")) return Promise.resolve(response(detail(taskA)));
      if (url.endsWith("/api/work-board/tasks/task-a/proposals") && (!init?.method || init.method === "GET")) {
        return new Promise<ReturnType<typeof response>>((resolve) => { resolveHydration = resolve; });
      }
      if (url.endsWith("/api/work-board/tasks/task-a/decompose") && init?.method === "POST") {
        return new Promise<ReturnType<typeof response>>((resolve) => { resolveProposal = resolve; });
      }
      return Promise.resolve(response({}));
    });

    render(<WorkBoardPanel ownerPrincipalId="operator:one" ownerSessionId="operator-session-1" />);
    fireEvent.click(await screen.findByRole("button", { name: "Open task Task A" }));
    fireEvent.click(await screen.findByRole("button", { name: "Decompose for review" }));
    await waitFor(() => expect(resolveProposal).not.toBeNull());

    await act(async () => {
      resolveProposal?.(response({
        kind: "decompose",
        proposal_id: "new-proposal",
        proposal_revision: 1,
        parent_task_id: taskA.task_id,
        parent_revision: taskA.task_revision,
        proposal_digest: "d".repeat(64),
        expires_at: "2099-01-03T00:00:00Z",
        proposed_tasks: [{
          task_id: "new-child",
          title: "Fresh POST preview",
          capability_id: "goal-snapshot-to-file",
          typed_input_ref: "workspace-json:inputs/fresh.json",
          typed_input_digest: "e".repeat(64),
          executor_id: "executor-local",
        }],
        proposed_links: [],
        estimated_cost: "0 local units",
        blocked_reason: null,
        status: "proposed",
      }));
      await Promise.resolve();
    });
    expect(await screen.findByText("Fresh POST preview")).toBeInTheDocument();

    await act(async () => {
      resolveHydration?.(response({
        proposals: [{
          kind: "decompose",
          proposal_id: "old-proposal",
          proposal_revision: 1,
          parent_task_id: taskA.task_id,
          parent_revision: taskA.task_revision,
          proposal_digest: "f".repeat(64),
          expires_at: "2099-01-03T00:00:00Z",
          proposed_tasks: [{
            task_id: "old-child",
            title: "Stale persisted preview",
            capability_id: "goal-snapshot-to-file",
            executor_id: "executor-local",
          }],
          proposed_links: [],
          estimated_cost: "0 local units",
          blocked_reason: null,
          status: "proposed",
        }],
      }));
      await Promise.resolve();
    });
    expect(screen.getByText("Fresh POST preview")).toBeInTheDocument();
    expect(screen.queryByText("Stale persisted preview")).not.toBeInTheDocument();
  });

  it("aborts a pending dependency link on unmount without refreshing after cleanup", async () => {
    const parent = task({ task_id: "task-parent", title: "Parent task" });
    const child = task({ task_id: "task-child", creation_sequence: 2, title: "Child task" });
    let resolveLink: ((value: ReturnType<typeof response>) => void) | null = null;
    const linkRequest = { signal: null as AbortSignal | null };
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/api/work-board/tasks?") && !url.match(/\/tasks\/[^?]+/)) return Promise.resolve(response(page([parent, child])));
      if (url.includes("/api/work-board/events")) return Promise.resolve(response(events()));
      if (url.endsWith("/api/goals/tree")) return Promise.resolve(response([]));
      if (url.endsWith("/api/work-board/tasks/task-child")) return Promise.resolve(response(detail(child)));
      if (url.endsWith("/api/work-board/links") && init?.method === "POST") {
        linkRequest.signal = init.signal as AbortSignal;
        return new Promise<ReturnType<typeof response>>((resolve) => { resolveLink = resolve; });
      }
      return Promise.resolve(response({}));
    });

    const { unmount } = render(<WorkBoardPanel />);
    fireEvent.click(await screen.findByRole("button", { name: "Open task Child task" }));
    fireEvent.change(await screen.findByLabelText("Parent task ID"), { target: { value: "task-parent" } });
    fireEvent.click(screen.getByRole("button", { name: "Add parent" }));
    await waitFor(() => expect(resolveLink).not.toBeNull());

    const callsBeforeUnmount = fetchMock.mock.calls.length;
    unmount();
    expect(linkRequest.signal?.aborted).toBe(true);
    await act(async () => { resolveLink?.(response({ link: {} })); });

    expect(fetchMock.mock.calls).toHaveLength(callsBeforeUnmount);
  });

  it("stops late snapshot and goal responses after unmount even when fetch ignores abort", async () => {
    let resolveSnapshot: ((value: ReturnType<typeof response>) => void) | null = null;
    let resolveGoals: ((value: ReturnType<typeof response>) => void) | null = null;
    const signals: { snapshot?: AbortSignal; goals?: AbortSignal } = {};
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/api/work-board/tasks?") && !url.match(/\/tasks\/[^?]+/)) {
        signals.snapshot = init?.signal as AbortSignal;
        return new Promise<ReturnType<typeof response>>((resolve) => { resolveSnapshot = resolve; });
      }
      if (url.endsWith("/api/goals/tree")) {
        signals.goals = init?.signal as AbortSignal;
        return new Promise<ReturnType<typeof response>>((resolve) => { resolveGoals = resolve; });
      }
      return Promise.resolve(response({ events: [], last_event_id: 0, gap: false }));
    });

    const { unmount } = render(<WorkBoardPanel />);
    await waitFor(() => {
      expect(resolveSnapshot).not.toBeNull();
      expect(resolveGoals).not.toBeNull();
    });
    const eventCallsBeforeUnmount = fetchMock.mock.calls.filter(([input]) => String(input).includes("/api/work-board/events")).length;
    unmount();
    expect(signals.snapshot?.aborted).toBe(true);
    expect(signals.goals?.aborted).toBe(true);

    await act(async () => {
      resolveSnapshot?.(response(page([task()])));
      resolveGoals?.(response([]));
    });

    expect(fetchMock.mock.calls.filter(([input]) => String(input).includes("/api/work-board/events"))).toHaveLength(eventCallsBeforeUnmount);
  });

  it("does not continue illegal-drag recovery after unmount when the snapshot resolves late", async () => {
    const currentTask = task({ status: "todo" });
    let taskPageCalls = 0;
    let resolveRefresh: ((value: ReturnType<typeof response>) => void) | null = null;
    let eventPageCalls = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/work-board/tasks?") && !url.match(/\/tasks\/[^?]+/)) {
        taskPageCalls += 1;
        if (taskPageCalls === 1) return Promise.resolve(response(page([currentTask], 7)));
        return new Promise<ReturnType<typeof response>>((resolve) => { resolveRefresh = resolve; });
      }
      if (url.includes("/api/work-board/events")) {
        eventPageCalls += 1;
        return Promise.resolve(response(events(7)));
      }
      if (url.endsWith("/api/goals/tree")) return Promise.resolve(response([]));
      return Promise.resolve(response({}));
    });

    const { unmount } = render(<WorkBoardPanel />);
    const card = await screen.findByRole("region", { name: "Todo column" });
    fireEvent.drop(screen.getByRole("region", { name: "Done column" }), {
      dataTransfer: { getData: () => currentTask.task_id },
    });
    await waitFor(() => expect(resolveRefresh).not.toBeNull());
    unmount();

    await act(async () => { resolveRefresh?.(response(page([currentTask], 7))); });

    expect(card).not.toBeInTheDocument();
    expect(eventPageCalls).toBe(1);
  });

  it("opens task artifact references with the canonical owner session and run context", async () => {
    const reference = { artifact_id: "artifact:notes/result.md", file_path: "notes/result.md", content_sha256: "b".repeat(64), verified: true };
    const currentTask = task({
      title: "Artifact task",
      owner_session_id: "canonical-owner-session",
      origin_session_id: "origin-session-from-another-thread",
      artifact_refs: [reference],
      result_refs: [],
    });
    const onInspectArtifact = vi.fn();
    taskResponse(fetchMock, currentTask);
    render(<WorkBoardPanel onInspectArtifact={onInspectArtifact} />);

    fireEvent.click(await screen.findByRole("button", { name: "Open task Artifact task" }));
    fireEvent.click(await screen.findByRole("button", { name: "Inspect execution evidence notes/result.md" }));

    expect(onInspectArtifact).toHaveBeenCalledWith({
      reference,
      ownerSessionId: "canonical-owner-session",
      workflowRunId: null,
      parentWorkflowRunId: null,
    });
  });

  it("uses the registered child durable run for a board result artifact", async () => {
    const reference = {
      job_id: "child-run-1",
      workflow_run_id: "parent-run-1",
      artifact_id: "art_" + "a".repeat(24),
      file_path: "notes/child-output.md",
      content_sha256: "b".repeat(64),
      verified: true,
    };
    const currentTask = task({
      title: "Child result artifact",
      artifact_refs: [],
      result_refs: [reference],
      latest_attempt: endedAttempt({ workflow_run_id: "parent-run-1" }),
    });
    taskResponse(fetchMock, currentTask, 7, detail(currentTask, { attempts: [currentTask.latest_attempt!] }));
    const onInspectArtifact = vi.fn();
    render(<WorkBoardPanel onInspectArtifact={onInspectArtifact} />);

    fireEvent.click(await screen.findByRole("button", { name: "Open task Child result artifact" }));
    fireEvent.click(await screen.findByRole("button", { name: "Inspect execution evidence notes/child-output.md" }));

    expect(onInspectArtifact).toHaveBeenCalledWith({
      reference,
      ownerSessionId: "operator-session-1",
      workflowRunId: "child-run-1",
      parentWorkflowRunId: "parent-run-1",
    });
  });

  it("passes the canonical owner session for linked workflow evidence", async () => {
    const currentTask = task({
      title: "Workflow evidence task",
      owner_session_id: "canonical-owner-session",
      origin_session_id: "origin-session-from-another-thread",
      latest_attempt: endedAttempt({ workflow_run_id: "workflow-run-1" }),
      artifact_refs: [{ workflow_run_id: "workflow-run-1" }],
    });
    taskResponse(fetchMock, currentTask, 7, detail(currentTask, { attempts: [currentTask.latest_attempt!] }));
    const onInspectWorkflowRun = vi.fn();
    render(<WorkBoardPanel onInspectWorkflowRun={onInspectWorkflowRun} />);

    fireEvent.click(await screen.findByRole("button", { name: "Open task Workflow evidence task" }));
    fireEvent.click(screen.getByRole("button", { name: "Open workflow evidence" }));

    expect(onInspectWorkflowRun).toHaveBeenCalledWith("workflow-run-1", "canonical-owner-session");
  });

  it("shows a verified Inbox origin and routes review back to the existing Inbox inspector", async () => {
    const currentTask = task({ idempotency_scope: "guardian-inbox:disposition-12345678" });
    const candidate = guardianInboxCandidate();
    const onOpenInboxCandidate = vi.fn();
    fetchMock.mockClear();
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/guardian/inbox/disposition-12345678")) return Promise.resolve(response({ item: candidate }));
      if (url.includes("/api/work-board/tasks?") && !url.match(/\/tasks\/[^?]+/)) return Promise.resolve(response(page([currentTask])));
      if (url.includes("/api/work-board/events")) return Promise.resolve(response(events()));
      if (url.endsWith("/api/goals/tree")) return Promise.resolve(response([]));
      if (url.includes(`/api/work-board/tasks/${currentTask.task_id}`)) return Promise.resolve(response(detail(currentTask)));
      return Promise.resolve(response({}));
    });

    render(<WorkBoardPanel onOpenInboxCandidate={onOpenInboxCandidate} />);
    fireEvent.click(await screen.findByRole("button", { name: "Open task Bounded task" }));
    expect(await screen.findByText("Created from Inbox candidate")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Review Inbox decision" }));

    expect(onOpenInboxCandidate).toHaveBeenCalledWith(expect.objectContaining({
      id: candidate.id,
      state: "accepted",
      task_id: currentTask.task_id,
    }));
    expect(fetchMock.mock.calls.filter(([input]) => String(input).includes("/api/guardian/inbox/"))).toHaveLength(1);
  });

  it.each([
    ["a mismatched task", guardianInboxCandidate({ task_id: "another-task" }), 200],
    ["a non-accepted candidate", guardianInboxCandidate({ state: "pending" }), 200],
    ["a missing candidate", { detail: { code: "not_found" } }, 404],
  ])("does not claim an Inbox origin after %s", async (_label, payload, status) => {
    const currentTask = task({ idempotency_scope: "guardian-inbox:disposition-12345678" });
    fetchMock.mockClear();
    fetchMock.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/guardian/inbox/disposition-12345678")) return Promise.resolve(response(payload, status === 200, status));
      if (url.includes("/api/work-board/tasks?") && !url.match(/\/tasks\/[^?]+/)) return Promise.resolve(response(page([currentTask])));
      if (url.includes("/api/work-board/events")) return Promise.resolve(response(events()));
      if (url.endsWith("/api/goals/tree")) return Promise.resolve(response([]));
      if (url.includes(`/api/work-board/tasks/${currentTask.task_id}`)) return Promise.resolve(response(detail(currentTask)));
      return Promise.resolve(response({}));
    });

    render(<WorkBoardPanel />);
    fireEvent.click(await screen.findByRole("button", { name: "Open task Bounded task" }));
    await screen.findByRole("region", { name: "Task details for Bounded task" });
    await waitFor(() => expect(fetchMock.mock.calls.filter(([input]) => String(input).includes("/api/guardian/inbox/")).length).toBe(1));
    expect(screen.queryByText("Created from Inbox candidate")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Review Inbox decision" })).not.toBeInTheDocument();
  });

  it("does not fetch an Inbox origin for a malformed task scope", async () => {
    const currentTask = task({ idempotency_scope: "guardian-inbox:../unsafe" });
    fetchMock.mockClear();
    taskResponse(fetchMock, currentTask);

    render(<WorkBoardPanel />);
    fireEvent.click(await screen.findByRole("button", { name: "Open task Bounded task" }));
    await screen.findByRole("region", { name: "Task details for Bounded task" });

    expect(fetchMock.mock.calls.some(([input]) => String(input).includes("/api/guardian/inbox/"))).toBe(false);
    expect(screen.queryByText("Created from Inbox candidate")).not.toBeInTheDocument();
  });

  it("opens attempt receipt artifacts with their immutable workflow run context", async () => {
    const reference = { artifact_id: "artifact:attempt-output", file_path: "artifacts/output.md", verified: true };
    const currentTask = task({ title: "Attempt artifact task" });
    taskResponse(fetchMock, currentTask, 7, detail(currentTask, {
      attempts: [endedAttempt({ receipt_refs: [reference] })],
    }));
    const onInspectArtifact = vi.fn();
    render(<WorkBoardPanel onInspectArtifact={onInspectArtifact} />);

    fireEvent.click(await screen.findByRole("button", { name: "Open task Attempt artifact task" }));
    fireEvent.click(await screen.findByRole("button", { name: "Inspect execution evidence artifacts/output.md" }));

    expect(onInspectArtifact).toHaveBeenCalledWith({
      reference,
      ownerSessionId: "operator-session-1",
      workflowRunId: "workflow-run-1",
      parentWorkflowRunId: "workflow-run-1",
    });
  });

  it("projects BrowserRunner progress and artifact receipts into the owner-bound inspector", async () => {
    const browserReference = {
      artifact_ref: "artifacts/browser/result.json",
      artifact_sha256: "c".repeat(64),
      checkpoint_id: "action-0-post-checks",
      action_index: 0,
      action_count: 2,
      request_count: 3,
      durable_status: "succeeded",
      cleanup_status: "cleanup_verified",
      memory_status: "no_learning",
      job_id: "browser-job-1",
      workflow_run_id: "workflow-run-1",
      readback_id: "readback-browser-1",
      verified: true,
    };
    const currentTask = task({ title: "Browser result task" });
    taskResponse(fetchMock, currentTask, 7, detail(currentTask, {
      attempts: [endedAttempt({ receipt_refs: [browserReference] })],
    }));
    const onInspectArtifact = vi.fn();
    render(<WorkBoardPanel onInspectArtifact={onInspectArtifact} />);

    fireEvent.click(await screen.findByRole("button", { name: "Open task Browser result task" }));
    expect(await screen.findByText(/Browser progress · checkpoint action-0-post-checks · action 1\/2 · 3 requests/)).toBeInTheDocument();
    expect(screen.getByText("Browser artifact receipt artifacts/browser/result.json")).toBeInTheDocument();
    expect(screen.getByText("Cleanup cleanup_verified")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Inspect execution evidence artifacts/browser/result.json" }));

    expect(onInspectArtifact).toHaveBeenCalledWith({
      reference: {
        ...browserReference,
        file_path: "artifacts/browser/result.json",
        content_sha256: "c".repeat(64),
      },
      ownerSessionId: "operator-session-1",
      workflowRunId: "browser-job-1",
      parentWorkflowRunId: "workflow-run-1",
    });
  });

  it("renders the canonical owner-bound browser execution DTO and keeps unknown progress explicit", async () => {
    const currentTask = task({
      title: "Canonical browser execution",
      capability_id: "browser.public-task.v1",
    });
    const browserExecution = {
      capability_id: "browser.public-task.v1" as const,
      job_id: "browser-task:task-1:attempt-1",
      durable_status: "running",
      action_index: 1,
      action_count: 3,
      request_count: 4,
      cleanup_status: "cleanup_unknown" as const,
      memory_status: "unknown" as const,
      readback_id: null,
      artifact_id: "browser-artifact-1",
      file_path: "artifacts/browser/result.json",
      content_sha256: "d".repeat(64),
    };
    const onInspectArtifact = vi.fn();
    taskResponse(fetchMock, currentTask, 7, detail(currentTask, {
      attempts: [endedAttempt({
        workflow_run_id: "browser-task:task-1:attempt-1",
        browser_execution: browserExecution,
      })],
    }));
    render(<WorkBoardPanel onInspectArtifact={onInspectArtifact} />);
    fireEvent.click(await screen.findByRole("button", { name: "Open task Canonical browser execution" }));
    const receipt = await screen.findByLabelText("Browser durable execution receipt");
    expect(receipt).toHaveTextContent(/Browser durable execution.*status running/);
    expect(receipt).toHaveTextContent("Browser progress · action 2/3 · 4 requests");
    expect(receipt).toHaveTextContent("Cleanup cleanup_unknown · Memory unknown");
    fireEvent.click(screen.getByRole("button", { name: "Inspect execution evidence artifacts/browser/result.json" }));
    expect(onInspectArtifact).toHaveBeenCalledWith({
      reference: {
        artifact_id: "browser-artifact-1",
        file_path: "artifacts/browser/result.json",
        content_sha256: "d".repeat(64),
        job_id: "browser-task:task-1:attempt-1",
        verified: true,
      },
      ownerSessionId: "operator-session-1",
      workflowRunId: "browser-task:task-1:attempt-1",
      parentWorkflowRunId: "browser-task:task-1:attempt-1",
    });
  });

  it("uses the verified browser DTO on task.latest_attempt when the attempts list is metadata-only", async () => {
    const browserExecution = {
      capability_id: "browser.public-task.v1" as const,
      job_id: "browser-task:task-1:attempt-1",
      durable_status: "succeeded",
      action_index: 1,
      action_count: 2,
      request_count: 2,
      cleanup_status: "cleanup_verified" as const,
      memory_status: "no_learning" as const,
      readback_id: "readback-detail-1",
      artifact_id: "artifact-detail-1",
      file_path: "artifacts/browser/detail.json",
      content_sha256: "f".repeat(64),
    };
    const latestAttempt = endedAttempt({ browser_execution: browserExecution });
    const currentTask = task({
      title: "Browser detail projection",
      capability_id: "browser.public-task.v1",
      latest_attempt: latestAttempt,
    });
    taskResponse(fetchMock, currentTask, 7, detail(currentTask, {
      // The real detail endpoint keeps the attempts list metadata-only while
      // enriching task.latest_attempt with the verified browser projection.
      attempts: [endedAttempt({ attempt_id: latestAttempt.attempt_id, workflow_run_id: latestAttempt.workflow_run_id })],
    }));
    const onInspectArtifact = vi.fn();
    render(<WorkBoardPanel onInspectArtifact={onInspectArtifact} />);

    fireEvent.click(await screen.findByRole("button", { name: "Open task Browser detail projection" }));
    const receipt = await screen.findByLabelText("Browser durable execution receipt");
    expect(receipt).toHaveTextContent("Browser durable execution");
    expect(receipt).toHaveTextContent("status succeeded");
    expect(receipt).toHaveTextContent("2 requests");
    fireEvent.click(screen.getByRole("button", { name: "Inspect execution evidence artifacts/browser/detail.json" }));
    expect(onInspectArtifact).toHaveBeenCalledWith({
      reference: {
        artifact_id: "artifact-detail-1",
        file_path: "artifacts/browser/detail.json",
        content_sha256: "f".repeat(64),
        job_id: "browser-task:task-1:attempt-1",
        readback_id: "readback-detail-1",
        verified: true,
      },
      ownerSessionId: "operator-session-1",
      workflowRunId: "browser-task:task-1:attempt-1",
      parentWorkflowRunId: "workflow-run-1",
    });
  });

  it("shows the server quarantine wait reason without inventing browser progress", async () => {
    const currentTask = task({
      title: "Browser cleanup waiter",
      capability_id: "browser.public-task.v1",
      status: "ready",
      dispatch_wait_reason: "browser_cleanup_required",
    });
    taskResponse(fetchMock, currentTask, 7, detail(currentTask));
    render(<WorkBoardPanel />);

    expect(await screen.findByText("Dispatch waiting: browser cleanup recovery is required")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Open task Browser cleanup waiter" }));
    const details = await screen.findByRole("region", { name: "Task details for Browser cleanup waiter" });
    expect(within(details).getByText("Dispatch waiting: browser cleanup recovery is required before this task can run.")).toBeInTheDocument();
    expect(screen.queryByLabelText("Browser durable execution receipt")).not.toBeInTheDocument();
  });

  it("does not invent browser progress or a success receipt for a missing or foreign execution DTO", async () => {
    const currentTask = task({ title: "Unverified browser execution", capability_id: "browser.public-task.v1" });
    taskResponse(fetchMock, currentTask, 7, detail(currentTask, {
      attempts: [endedAttempt({
        browser_execution: {
          capability_id: "other.capability" as unknown as "browser.public-task.v1",
          job_id: "",
          durable_status: "succeeded",
          action_index: 7,
          action_count: 8,
          request_count: 32,
          cleanup_status: "cleanup_verified",
          memory_status: "no_learning",
          readback_id: "foreign-readback",
          artifact_id: "foreign-artifact",
          file_path: "artifacts/foreign.json",
          content_sha256: "e".repeat(64),
        },
      })],
    }));
    render(<WorkBoardPanel />);
    fireEvent.click(await screen.findByRole("button", { name: "Open task Unverified browser execution" }));
    const receipt = await screen.findByLabelText("Browser durable execution receipt");
    expect(receipt).toHaveTextContent(/receipt unavailable/i);
    expect(receipt).not.toHaveTextContent(/status succeeded/);
    expect(receipt).not.toHaveTextContent(/32 requests/);
    expect(screen.queryByRole("button", { name: /Inspect execution evidence artifacts\/foreign\.json/ })).not.toBeInTheDocument();
  });

  it("retries a create after a transient 429 with the same payload and idempotency key after remount", async () => {
    const goal = {
      id: "goal-pending-create",
      parent_id: null,
      path: "goal-pending-create",
      level: "daily",
      title: "Pending create goal",
      description: null,
      status: "active",
      domain: "productivity",
      start_date: null,
      due_date: null,
      revision: 1,
    };
    const createdTask = task({ task_id: "task-created-once", title: "Create once", goal_id: goal.id, goal_revision: 1 });
    let postCount = 0;
    let accepted = false;
    let retryPayload: Record<string, unknown> | null = null;
    const firstRequest = { payload: null as Record<string, unknown> | null };
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (isTaskTypesUrl(url)) return Promise.resolve(response(TASK_TYPES_RESPONSE));
      if (url.includes("/api/work-board/tasks?") && !url.match(/\/tasks\/[^?]+/)) return Promise.resolve(response(page(accepted ? [createdTask] : [])));
      if (url.includes("/api/work-board/events")) return Promise.resolve(response(events()));
      if (url.endsWith("/api/goals/tree")) return Promise.resolve(response([goal]));
      if (url.endsWith(`/api/work-board/goals/${goal.id}/execution-limits`)) return Promise.resolve(response(limits(1)));
      if (url.endsWith("/api/work-board/tasks") && init?.method === "POST") {
        postCount += 1;
        const payload = JSON.parse(String(init.body)) as Record<string, unknown>;
        if (postCount === 1) {
          firstRequest.payload = payload;
          // Simulate a gateway rate-limit response after the server accepted the task.
          accepted = true;
          return Promise.resolve(response({ detail: { code: "rate_limited", message: "Retry after a short delay." } }, false, 429));
        }
        retryPayload = payload;
        return Promise.resolve(response({ task: createdTask, idempotent_replay: true }));
      }
      if (url.endsWith(`/api/work-board/tasks/${createdTask.task_id}`)) return Promise.resolve(response(detail(createdTask)));
      return Promise.resolve(response({}));
    });

    const props = { ownerPrincipalId: "operator:pending-create", ownerSessionId: "session:pending-create" };
    const firstMount = render(<WorkBoardPanel {...props} />);
    await chooseNewTask("Add a task by hand");
    fireEvent.change(await screen.findByLabelText("Title"), { target: { value: "Create once" } });
    fireEvent.change(screen.getByLabelText("Goal"), { target: { value: goal.id } });
    fireEvent.click(screen.getByRole("button", { name: "Create in Triage" }));
    await waitFor(() => expect(postCount).toBe(1));
    expect(await within(screen.getByRole("dialog", { name: "Create a goal-linked task" })).findByRole("status")).toHaveTextContent(/unconfirmed receipt/i);
    firstMount.unmount();

    render(<WorkBoardPanel {...props} />);
    const dialog = await screen.findByRole("dialog", { name: "Create a goal-linked task" });
    expect(within(dialog).getByLabelText("Title")).toHaveValue("Create once");
    expect(within(dialog).getByLabelText("Title")).toBeDisabled();
    expect(within(dialog).getByRole("status")).toHaveTextContent(/unconfirmed receipt/i);
    fireEvent.click(within(dialog).getByRole("button", { name: "Retry create and reconcile" }));

    await waitFor(() => expect(postCount).toBe(2));
    expect(retryPayload).toEqual(firstRequest.payload);
    expect(await screen.findByRole("region", { name: "Task details for Create once" })).toBeInTheDocument();
  });

  it.each(["edit", "comment", "action"] as const)("does not resume %s work after unmount", async (mutation) => {
    const blocked = task({ status: "blocked", block_reason: "Waiting for a grant", recovery_action: "unblock" });
    let resolveMutation: ((value: ReturnType<typeof response>) => void) | null = null;
    const mutationRequest = { signal: null as AbortSignal | null };
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/api/work-board/tasks?") && !url.match(/\/tasks\/[^?]+/)) return Promise.resolve(response(page([blocked])));
      if (url.includes("/api/work-board/events")) return Promise.resolve(response(events()));
      if (url.endsWith("/api/goals/tree")) return Promise.resolve(response([]));
      if (url.includes("/api/work-board/goals/goal-1/execution-limits")) return Promise.resolve(response(limits()));
      if (url.endsWith("/api/work-board/tasks/task-1") && !init?.method) return Promise.resolve(response(detail(blocked)));
      const isEdit = mutation === "edit" && url.endsWith("/api/work-board/tasks/task-1") && init?.method === "PATCH";
      const isComment = mutation === "comment" && url.endsWith("/api/work-board/tasks/task-1/comments") && init?.method === "POST";
      const isAction = mutation === "action" && url.endsWith("/api/work-board/tasks/task-1/actions") && init?.method === "POST";
      if (isEdit || isComment || isAction) {
        mutationRequest.signal = init?.signal as AbortSignal;
        return new Promise<ReturnType<typeof response>>((resolve) => { resolveMutation = resolve; });
      }
      return Promise.resolve(response({}));
    });

    const { unmount } = render(<WorkBoardPanel />);
    fireEvent.click(await screen.findByRole("button", { name: "Open task Bounded task" }));
    const details = await screen.findByRole("region", { name: "Task details for Bounded task" });
    if (mutation === "edit") {
      fireEvent.click(within(details).getByRole("button", { name: "Edit bounded fields" }));
      fireEvent.change(within(details).getByLabelText("Title"), { target: { value: "Changed while mounted" } });
      fireEvent.click(within(details).getByRole("button", { name: "Save with current revision" }));
    } else if (mutation === "comment") {
      fireEvent.change(within(details).getByLabelText("Comment"), { target: { value: "A bounded comment" } });
      fireEvent.click(within(details).getByRole("button", { name: "Add comment" }));
    } else {
      fireEvent.change(within(details).getByLabelText("Resolution"), { target: { value: "Grant rechecked" } });
      fireEvent.click(within(details).getByRole("button", { name: "Unblock after rechecking authority" }));
    }
    await waitFor(() => expect(resolveMutation).not.toBeNull());
    const callsBeforeUnmount = fetchMock.mock.calls.length;
    unmount();
    expect(mutationRequest.signal?.aborted).toBe(true);
    await act(async () => { resolveMutation?.(response({ task: blocked, comment: {} })); });
    expect(fetchMock.mock.calls).toHaveLength(callsBeforeUnmount);
  });

  it("opens target-path and effect receipts through the owning workflow evidence action", async () => {
    const reference = { effect_id_digest: "f746f14e3e58f2e3", target_path: "artifacts/output.md", workflow_run_id: "workflow-run-1", readback_status: "unknown" as const };
    const currentTask = task({
      title: "Readback task",
      owner_session_id: "canonical-owner-session",
      origin_session_id: "origin-session-from-another-thread",
      latest_attempt: endedAttempt({ workflow_run_id: "workflow-run-1", receipt_refs: [reference] }),
    });
    taskResponse(fetchMock, currentTask, 7, detail(currentTask, { attempts: [endedAttempt({ workflow_run_id: "workflow-run-1", receipt_refs: [reference] })] }));
    const onInspectArtifact = vi.fn();
    render(<WorkBoardPanel onInspectArtifact={onInspectArtifact} />);

    fireEvent.click(await screen.findByRole("button", { name: "Open task Readback task" }));
    fireEvent.click(await screen.findByRole("button", { name: "Inspect execution evidence artifacts/output.md" }));

    expect(onInspectArtifact).toHaveBeenCalledWith({
      reference,
      ownerSessionId: "canonical-owner-session",
      workflowRunId: "workflow-run-1",
      parentWorkflowRunId: "workflow-run-1",
    });
  });

  it("keeps task details modeless and restores focus to the opener when closed", async () => {
    const currentTask = task({ title: "Modeless details" });
    taskResponse(fetchMock, currentTask);
    render(<WorkBoardPanel />);

    const opener = await screen.findByRole("button", { name: "Open task Modeless details" });
    fireEvent.click(opener);
    const panel = await screen.findByRole("region", { name: "Task details for Modeless details" });

    expect(panel).not.toHaveAttribute("aria-modal");
    expect(document.activeElement).toBe(panel);
    expect(opener.closest("[inert]")).toBeNull();

    opener.focus();
    expect(document.activeElement).toBe(opener);

    fireEvent.click(within(panel).getByRole("button", { name: "Close task details" }));
    await waitFor(() => expect(screen.queryByRole("region", { name: "Task details for Modeless details" })).not.toBeInTheDocument());
    expect(document.activeElement).toBe(opener);
  });

  it.each([
    ["Add a task by hand", "Create a goal-linked task"],
    ["Check public web pages", "Public browser task"],
    ["Prepare for a meeting", "Prepare for a calendar meeting"],
    ["Fix code in a repository", "Repository repair"],
  ])("keeps the selected task drawer behind the %s form", async (action, dialogName) => {
    taskResponse(fetchMock, task({ title: "Preserved selection" }));
    render(<WorkBoardPanel />);
    fireEvent.click(await screen.findByRole("button", { name: "Open task Preserved selection" }));
    const drawer = await screen.findByRole("region", { name: "Task details for Preserved selection" });
    const opener = screen.getByRole("button", { name: "New task" });
    opener.focus();
    await chooseNewTask(action);

    const dialog = await screen.findByRole("dialog", { name: dialogName });
    expect(dialog).toBeVisible();
    expect(dialog.closest("section[aria-label='Tasks']")).toBeNull();
    expect(drawer).not.toBeVisible();
    expect(screen.queryByRole("region", { name: "Task details for Preserved selection" })).not.toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole("button", { name: action === "Add a task by hand" ? "Cancel" : "Close" }));

    await waitFor(() => expect(screen.queryByRole("dialog", { name: dialogName })).not.toBeInTheDocument());
    expect(screen.getByRole("region", { name: "Task details for Preserved selection" })).toBe(drawer);
    expect(drawer).toBeVisible();
  });

  it("starts with one New task menu and the board, not a row of task buttons (#1368)", async () => {
    taskResponse(fetchMock, task());
    render(<WorkBoardPanel />);
    expect(await screen.findByRole("region", { name: "Triage column" })).toBeInTheDocument();
    const newTask = screen.getByRole("button", { name: "New task" });
    expect(newTask).toHaveAttribute("aria-haspopup", "menu");
    expect(screen.getByRole("button", { name: "Refresh board" })).toBeInTheDocument();
    for (const old of ["Describe a task", "Prepare communications", "Create task", "Public browser task", "Research dossier",
      "Isolated JSON formatter", "Reviewed authored package", "Private invoice comparison", "NEAR text question",
      "Calendar meeting prep", "Repository repair"]) {
      expect(screen.queryByRole("button", { name: old })).not.toBeInTheDocument();
    }
    fireEvent.click(newTask);
    const items = await screen.findAllByRole("menuitem");
    expect(items.map((item) => item.getAttribute("data-task-type"))).toEqual(TASK_TYPES_RESPONSE.task_types.map((item) => item.id));
  });

  it.each([
    ["Describe a task", "Describe a task"],
    ["Prepare replies and meeting notes", "Prepare communications"],
    ["Research a question", "Create finite research dossier"],
    ["Tidy up JSON", "Create isolated JSON formatter"],
    ["Run a tool you added", "Create reviewed authored package task"],
    ["Compare two invoices", "Create private invoice comparison"],
    ["Ask a private model", "Create NEAR text question"],
  ])("opens the same form from the New task menu: %s", async (label, dialogName) => {
    taskResponse(fetchMock, task());
    render(<WorkBoardPanel />);
    await chooseNewTask(label);
    expect(await screen.findByRole("dialog", { name: dialogName })).toBeInTheDocument();
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
  });

  it("traps focus in the create dialog above a selected task, closes on Escape, and restores focus", async () => {
    taskResponse(fetchMock, task());
    render(<WorkBoardPanel />);
    fireEvent.click(await screen.findByRole("button", { name: "Open task Bounded task" }));
    const drawer = await screen.findByRole("region", { name: "Task details for Bounded task" });
    const opener = await screen.findByRole("button", { name: "New task" });
    await chooseNewTask("Add a task by hand");
    const dialog = await screen.findByRole("dialog", { name: "Create a goal-linked task" });
    expect(drawer).not.toBeVisible();
    const focusables = Array.from(dialog.querySelectorAll<HTMLElement>("button:not([disabled]), input:not([disabled]):not([type=\"hidden\"]), select:not([disabled]), textarea:not([disabled])"));
    expect(document.activeElement).toBe(focusables[0]);
    const backgroundIsInert = () => {
      for (let element: HTMLElement | null = opener; element; element = element.parentElement) {
        if (element.inert) return true;
      }
      return false;
    };
    expect(backgroundIsInert()).toBe(true);

    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    expect(first).toBeDefined();
    expect(last).toBeDefined();
    first?.focus();
    fireEvent.keyDown(document, { key: "Tab", shiftKey: true });
    expect(document.activeElement).toBe(last);
    fireEvent.keyDown(document, { key: "Tab" });
    expect(document.activeElement).toBe(first);
    fireEvent.keyDown(document, { key: "Escape" });

    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Create a goal-linked task" })).not.toBeInTheDocument());
    expect(document.activeElement).toBe(opener);
    expect(backgroundIsInert()).toBe(false);
    expect(drawer).toBeVisible();
  });

  it("refreshes canonical detail and snapshot after a stale revision conflict", async () => {
    const blocked = task({ status: "blocked", title: "Blocked authority", block_reason: "Grant expired", recovery_action: "unblock" });
    const refreshed = task({ ...blocked, task_revision: 4, block_reason: "Grant restored" });
    taskResponse(fetchMock, blocked);
    let actionCalls = 0;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/api/work-board/tasks/") && init?.method === "POST") {
        actionCalls += 1;
        return Promise.resolve(response({ detail: { code: "revision_conflict", message: "The task revision is stale." } }, false, 409));
      }
      if (url.includes("/api/work-board/tasks?") && !url.match(/\/tasks\/[^?]+/)) return Promise.resolve(response(page([refreshed])));
      if (url.includes("/api/work-board/events")) return Promise.resolve(response(events()));
      if (url.endsWith("/api/goals/tree")) return Promise.resolve(response([]));
      if (url.includes("/api/work-board/goals/goal-1/execution-limits")) return Promise.resolve(response(limits()));
      if (url.includes("/api/work-board/tasks/task-1")) return Promise.resolve(response(detail(refreshed)));
      return Promise.resolve(response({}));
    });

    render(<WorkBoardPanel />);
    fireEvent.click(await screen.findByRole("button", { name: "Open task Blocked authority" }));
    const resolution = await screen.findByLabelText("Resolution");
    fireEvent.change(resolution, { target: { value: "The grant was restored and rechecked." } });
    fireEvent.click(screen.getByRole("button", { name: "Unblock after rechecking authority" }));

    await waitFor(() => expect(actionCalls).toBe(1));
    await waitFor(() => expect(screen.getByText(/task revision is stale/i)).toBeInTheDocument());
    const taskListCalls = fetchMock.mock.calls.filter(([input]) => String(input).includes("/api/work-board/tasks?"));
    const detailCalls = fetchMock.mock.calls.filter(([input]) => String(input).includes("/api/work-board/tasks/task-1"));
    expect(taskListCalls.length).toBeGreaterThanOrEqual(2);
    expect(detailCalls.length).toBeGreaterThanOrEqual(2);
    expect(screen.getByText(/revision 4/)).toBeInTheDocument();
  });

  it("shows unknown-effect reconciliation and does not offer retry", async () => {
    const unknown = task({
      status: "blocked",
      title: "Unknown external effect",
      block_kind: "unknown_effect",
      block_reason: "The destination outcome cannot be proven.",
      recovery_action: "reconcile_external_effect",
      latest_attempt: null,
    });
    taskResponse(fetchMock, unknown);

    render(<WorkBoardPanel />);
    fireEvent.click(await screen.findByRole("button", { name: "Open task Unknown external effect" }));

    expect(await screen.findByText(/External effect or cost is unresolved/i)).toBeInTheDocument();
    expect(within(screen.getByRole("region", { name: "Task details for Unknown external effect" })).getByText("Blocked: The destination outcome cannot be proven.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Retry/ })).not.toBeInTheDocument();
  });

  it("explains a retry-safe Board draft runtime refusal", async () => {
    const refused = task({
      status: "blocked",
      title: "Mail reply draft",
      block_kind: "capability",
      block_reason: "board_worker_settlement_refused",
      recovery_action: "retry",
      latest_attempt: null,
    });
    taskResponse(fetchMock, refused);

    render(<WorkBoardPanel />);
    fireEvent.click(await screen.findByRole("button", { name: "Open task Mail reply draft" }));

    expect(within(screen.getByRole("region", { name: "Task details for Mail reply draft" })).getByText(
      "Blocked: board_worker_settlement_refused · Inference was spent, no external effect was made; safe to retry.")).toBeInTheDocument();
  });

  it("shows the server's exact fix for a Board draft runtime refusal (#1144)", async () => {
    const recovery = "Start the Cordis runtime (./manage.sh -e dev local up). Then retry; nothing was contacted.";
    taskResponse(fetchMock, task({
      status: "blocked",
      title: "Mail reply draft",
      block_kind: "capability",
      block_reason: "board_worker_runtime_unavailable",
      block_recovery: recovery,
      recovery_action: "restore_prerequisite",
      latest_attempt: null,
    }));

    render(<WorkBoardPanel />);
    const card = await screen.findByRole("button", { name: "Open task Mail reply draft" });
    const text = `Blocked: board_worker_runtime_unavailable · ${recovery}`;
    expect(within(card).getByText(text)).toBeInTheDocument();
    fireEvent.click(card);
    expect(within(screen.getByRole("region", { name: "Task details for Mail reply draft" })).getByText(text)).toBeInTheDocument();
  });

  it("shows review reviewer and evidence without inventing a verdict action", async () => {
    const review = task({
      status: "review",
      title: "Review verified output",
      requires_review: true,
      reviewer_id: "operator:reviewer",
      readback_status: "verified",
      verification_status: "passed",
    });
    taskResponse(fetchMock, review);

    render(<WorkBoardPanel />);
    fireEvent.click(await screen.findByRole("button", { name: "Open task Review verified output" }));

    expect(await screen.findByText(/Awaiting operator:reviewer/i)).toBeInTheDocument();
    expect(screen.getByText(/Verified readback · Passed verification/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Edit bounded fields" })).toBeDisabled();
    expect(screen.queryByRole("button", { name: /approve|complete review|request changes/i })).not.toBeInTheDocument();
  });

  it("sends only changed fields when editing a Ready task", async () => {
    const ready = task({ status: "ready", dispatch_rank: 1 });
    const renamed = task({ ...ready, title: "Renamed without changing execution authority", task_revision: 4 });
    let patchBody: Record<string, unknown> | null = null;
    let patchAccepted = false;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/api/work-board/tasks/task-1") && init?.method === "PATCH") {
        patchBody = JSON.parse(String(init.body)) as Record<string, unknown>;
        patchAccepted = true;
        return Promise.resolve(response({ task: renamed }));
      }
      if (url.includes("/api/work-board/tasks?") && !url.match(/\/tasks\/[^?]+/)) return Promise.resolve(response(page([patchAccepted ? renamed : ready], patchAccepted ? 8 : 7)));
      if (url.includes("/api/work-board/events")) return Promise.resolve(response(events(8)));
      if (url.endsWith("/api/goals/tree")) return Promise.resolve(response([]));
      if (url.includes("/api/work-board/goals/goal-1/execution-limits")) return Promise.resolve(response(limits()));
      if (url.includes("/api/work-board/tasks/task-1")) return Promise.resolve(response(detail(patchAccepted ? renamed : ready)));
      return Promise.resolve(response({}));
    });

    render(<WorkBoardPanel />);
    fireEvent.click(await screen.findByRole("button", { name: "Open task Bounded task" }));
    fireEvent.click(await screen.findByRole("button", { name: "Edit bounded fields" }));
    fireEvent.change(screen.getByLabelText("Title"), { target: { value: renamed.title } });
    fireEvent.click(screen.getByRole("button", { name: "Save with current revision" }));

    await waitFor(() => expect(patchBody).toEqual({ expected_revision: 3, title: renamed.title }));
  });

  it("requires acknowledgment of the current limit before a safe retry", async () => {
    const blocked = task({
      status: "blocked",
      block_kind: "transient",
      block_reason: "The local capability failed before dispatch.",
      recovery_action: "retry",
      latest_attempt: endedAttempt(),
    });
    let actionBody: Record<string, unknown> | null = null;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/api/work-board/tasks/task-1/actions")) {
        actionBody = JSON.parse(String(init?.body)) as Record<string, unknown>;
        return Promise.resolve(response({ task: task({ status: "ready", task_revision: 4 }) }));
      }
      if (url.includes("/api/work-board/tasks?") && !url.match(/\/tasks\/[^?]+/)) return Promise.resolve(response(page([blocked], 8)));
      if (url.includes("/api/work-board/events")) return Promise.resolve(response(events(8)));
      if (url.endsWith("/api/goals/tree")) return Promise.resolve(response([]));
      if (url.includes("/api/work-board/goals/goal-1/execution-limits")) return Promise.resolve(response(limits()));
      if (url.includes("/api/work-board/tasks/task-1")) return Promise.resolve(response(detail(blocked, { attempts: [endedAttempt()] })));
      return Promise.resolve(response({}));
    });
    vi.spyOn(window, "confirm").mockReturnValue(true);

    render(<WorkBoardPanel />);
    fireEvent.click(await screen.findByRole("button", { name: "Open task Bounded task" }));
    const retry = await screen.findByRole("button", { name: "Retry (new attempt)" });
    expect(retry).toBeDisabled();
    fireEvent.click(await screen.findByLabelText(/I acknowledge the server-derived runtime limit/i));
    await waitFor(() => expect(retry).toBeEnabled());
    fireEvent.click(retry);

    await waitFor(() => expect(actionBody).toEqual({ action: "retry", expected_revision: 3 }));
  });

  it("offers a revision-bound retry after a restored prerequisite is rechecked", async () => {
    const blocked = task({
      status: "blocked",
      block_kind: "capability_missing",
      block_reason: "The registered capability was unavailable.",
      recovery_action: "restore_prerequisite",
      latest_attempt: null,
    });
    let actionBody: Record<string, unknown> | null = null;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/api/work-board/tasks/task-1/actions")) {
        actionBody = JSON.parse(String(init?.body)) as Record<string, unknown>;
        return Promise.resolve(response({ task: task({ status: "todo", task_revision: 4 }) }));
      }
      if (url.includes("/api/work-board/tasks?") && !url.match(/\/tasks\/[^?]+/)) return Promise.resolve(response(page([blocked], 8)));
      if (url.includes("/api/work-board/events")) return Promise.resolve(response(events(8)));
      if (url.endsWith("/api/goals/tree")) return Promise.resolve(response([]));
      if (url.includes("/api/work-board/goals/goal-1/execution-limits")) return Promise.resolve(response(limits()));
      if (url.includes("/api/work-board/tasks/task-1")) return Promise.resolve(response(detail(blocked)));
      return Promise.resolve(response({}));
    });
    vi.spyOn(window, "confirm").mockReturnValue(true);

    render(<WorkBoardPanel />);
    fireEvent.click(await screen.findByRole("button", { name: "Open task Bounded task" }));
    const retry = await screen.findByRole("button", { name: "Retry after rechecking prerequisites (new attempt)" });
    expect(retry).toBeDisabled();
    fireEvent.click(await screen.findByLabelText(/I acknowledge the server-derived runtime limit/i));
    await waitFor(() => expect(retry).toBeEnabled());
    fireEvent.click(retry);

    await waitFor(() => expect(actionBody).toEqual({ action: "retry", expected_revision: 3 }));
  });

  it.each([
    ["close", "cancel" as const],
    ["nothing", null],
  ])("never offers Retry for a paid answer the server will not retry, and offers %s", async (_name, recoveryAction) => {
    const blocked = task({
      status: "blocked",
      title: "Cut-off draft",
      block_kind: "capability",
      block_reason: "near_tee_output_truncated",
      recovery_action: recoveryAction,
      latest_attempt: endedAttempt(),
    });
    let actionBody: unknown = null;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/api/work-board/tasks/task-1/actions")) {
        actionBody = JSON.parse(String(init?.body));
        return Promise.resolve(response({ task: task({ ...blocked, recovery_action: null, task_revision: 4 }) }));
      }
      if (url.includes("/api/work-board/tasks?") && !url.match(/\/tasks\/[^?]+/)) return Promise.resolve(response(page([blocked], 8)));
      if (url.includes("/api/work-board/events")) return Promise.resolve(response(events(8)));
      if (url.endsWith("/api/goals/tree")) return Promise.resolve(response([]));
      if (url.includes("/api/work-board/goals/goal-1/execution-limits")) return Promise.resolve(response(limits()));
      if (url.includes("/api/work-board/tasks/task-1")) return Promise.resolve(response(detail(blocked, { attempts: [endedAttempt()] })));
      return Promise.resolve(response({}));
    });
    vi.spyOn(window, "confirm").mockReturnValue(true);

    render(<WorkBoardPanel />);
    fireEvent.click(await screen.findByRole("button", { name: "Open task Cut-off draft" }));
    const details = await screen.findByRole("region", { name: "Task details for Cut-off draft" });
    expect(await within(details).findByText(/This attempt cannot be retried/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Retry/ })).not.toBeInTheDocument();
    if (!recoveryAction) {
      expect(screen.queryByRole("button", { name: "Close this run" })).not.toBeInTheDocument();
      return;
    }
    expect(within(details).getByText("Server recovery action: Close this run")).toBeInTheDocument();
    fireEvent.click(within(details).getByRole("button", { name: "Close this run" }));
    await waitFor(() => expect(actionBody).toEqual({ action: "cancel", expected_revision: 3 }));
  });

  it("submits an operator unblock with only the task revision and bounded resolution", async () => {
    const blocked = task({ status: "blocked", title: "Operator recovery", block_kind: "operator", recovery_action: "unblock", block_reason: "Waiting for operator input." });
    taskResponse(fetchMock, blocked);
    let actionBody: unknown = null;
    let currentTask = blocked;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/api/work-board/tasks/task-1/actions")) {
        actionBody = JSON.parse(String(init?.body));
        currentTask = { ...blocked, status: "todo", task_revision: 4 };
        return Promise.resolve(response({ task: currentTask }));
      }
      if (url.includes("/api/work-board/tasks?") && !url.match(/\/tasks\/[^?]+/)) return Promise.resolve(response(page([currentTask])));
      if (url.includes("/api/work-board/events")) return Promise.resolve(response(events()));
      if (url.endsWith("/api/goals/tree")) return Promise.resolve(response([]));
      if (url.includes("/api/work-board/goals/goal-1/execution-limits")) return Promise.resolve(response(limits()));
      if (url.includes("/api/work-board/tasks/task-1")) return Promise.resolve(response(detail(currentTask)));
      return Promise.resolve(response({}));
    });

    render(<WorkBoardPanel />);
    fireEvent.click(await screen.findByRole("button", { name: "Open task Operator recovery" }));
    fireEvent.change(await screen.findByLabelText("Resolution"), { target: { value: "The grant was restored and I rechecked the task authority." } });
    fireEvent.click(screen.getByRole("button", { name: "Unblock after rechecking authority" }));

    await waitFor(() => expect(actionBody).toEqual({
      action: "unblock",
      expected_revision: 3,
      resolution: "The grant was restored and I rechecked the task authority.",
    }));
    expect(JSON.stringify(actionBody)).not.toContain("run_id");
    expect(JSON.stringify(actionBody)).not.toContain("workflow_run_id");
  });

  it("restores an unknown public browser submission after Work Board remount with the same artifact request", async () => {
    const browserGoal = {
      id: "goal-browser-remount",
      parent_id: null,
      path: "/goal-browser-remount",
      level: "root" as const,
      title: "Browser remount goal",
      description: "A bounded public browser goal",
      status: "active" as const,
      domain: "research",
      start_date: null,
      due_date: null,
      sort_order: 0,
      revision: 4,
    };
    const browserTask = task({
      task_id: "task-browser-remount",
      title: "Read public page",
      owner_principal_id: "operator:browser-owner",
      owner_session_id: "session:browser-owner",
      goal_id: browserGoal.id,
      goal_revision: browserGoal.revision,
      capability_id: "browser.public-task.v1",
      input_artifact_id: "artifact-browser-remount",
    });
    const artifact = {
      artifact_id: "artifact-browser-remount",
      typed_input_ref: "workspace-json:artifacts/browser-remount.json",
      typed_input_digest: "b".repeat(64),
      capability_id: "browser.public-task.v1" as const,
      goal_id: browserGoal.id,
      goal_revision: browserGoal.revision,
      expires_at: "2026-10-01T12:00:00Z",
    };
    let artifactAttempts = 0;
    let taskAttempts = 0;
    let firstArtifactBody: unknown = null;
    let retryArtifactBody: unknown = null;
    fetchMock.mockImplementation((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (isTaskTypesUrl(url)) return Promise.resolve(response(TASK_TYPES_RESPONSE));
      if (url.includes("/api/work-board/tasks?") && !url.match(/\/tasks\/[^?]+/)) return Promise.resolve(response(page([], 0)));
      if (url.includes("/api/work-board/events")) return Promise.resolve(response(events(0)));
      if (url.endsWith("/api/goals/tree")) return Promise.resolve(response([browserGoal]));
      if (url.endsWith(`/api/work-board/goals/${browserGoal.id}/execution-limits`)) return Promise.resolve(response(limits(browserGoal.revision)));
      if (url.endsWith("/input-artifacts") && init?.method === "POST") {
        artifactAttempts += 1;
        const body = JSON.parse(String(init.body));
        if (artifactAttempts === 1) {
          firstArtifactBody = body;
          return Promise.reject(new TypeError("connection lost after artifact commit"));
        }
        retryArtifactBody = body;
        return Promise.resolve(response(artifact));
      }
      if (url.endsWith("/api/work-board/tasks") && init?.method === "POST") {
        taskAttempts += 1;
        return Promise.resolve(response({ task: browserTask, idempotent_replay: true }));
      }
      if (url.endsWith(`/api/work-board/tasks/${browserTask.task_id}`)) return Promise.resolve(response(detail(browserTask)));
      return Promise.resolve(response({}));
    });

    const props = { ownerPrincipalId: "operator:browser-owner", ownerSessionId: "session:browser-owner" };
    const firstMount = render(<WorkBoardPanel {...props} />);
    await chooseNewTask("Check public web pages");
    await waitFor(() => expect(screen.getByLabelText("Browser goal")).toHaveValue(browserGoal.id));
    fireEvent.change(await screen.findByLabelText("Browser start URL"), { target: { value: "https://public.example/docs" } });
    fireEvent.change(screen.getByLabelText("Approved URL prefixes"), { target: { value: "https://public.example/docs" } });
    fireEvent.change(screen.getByLabelText("Browser action 1 URL"), { target: { value: "https://public.example/docs" } });
    fireEvent.change(screen.getByLabelText("Final check 1 value"), { target: { value: "public.example" } });
    fireEvent.click(screen.getByRole("checkbox", { name: /I consent to this one bounded task/i }));
    fireEvent.click(screen.getByRole("button", { name: "Create public browser task" }));
    await screen.findByRole("button", { name: "Retry exact request" });
    firstMount.unmount();

    render(<WorkBoardPanel {...props} />);
    const restored = await screen.findByRole("dialog", { name: "Public browser task" });
    const retryButton = within(restored).getByRole("button", { name: "Retry exact request" });
    await waitFor(() => expect(within(restored).getByLabelText("Browser goal")).toHaveValue(browserGoal.id));
    expect(retryButton).toBeInTheDocument();
    fireEvent.click(retryButton);
    await waitFor(() => expect(taskAttempts).toBe(1));
    expect(retryArtifactBody).toEqual(firstArtifactBody);
    expect(artifactAttempts).toBe(2);
  });
  it("focuses the exact original Home output Attempt and never substitutes the latest Attempt", async () => { const first = endedAttempt(); const latest = endedAttempt({ attempt_id: "attempt-latest", fencing_token: 2 }); const currentTask = task({ latest_attempt: latest }); taskResponse(fetchMock, currentTask, 7, detail(currentTask, { attempts: [first, latest] })); render(<WorkBoardPanel focusTaskId="task-1" continuationOutput={{ kind: "output", task_id: "task-1", task_revision: 3, attempt_id: "attempt-1" }} />); const original = await screen.findByLabelText("Output Attempt attempt-1"); await waitFor(() => expect(original).toHaveFocus()); expect(await screen.findByLabelText("Output Attempt attempt-latest")).not.toHaveFocus(); expect(screen.getByLabelText("Selected Home output")).toHaveTextContent("Exact Attempt metadata found"); });
  it("reports a missing exact Home output without selecting another output", async () => { const latest = endedAttempt({ attempt_id: "attempt-latest" }); const currentTask = task({ latest_attempt: latest }); taskResponse(fetchMock, currentTask, 7, detail(currentTask, { attempts: [latest] })); render(<WorkBoardPanel focusTaskId="task-1" continuationOutput={{ kind: "output", task_id: "task-1", task_revision: 3, attempt_id: "missing-original" }} />); await screen.findByLabelText("Selected Home output"); expect(screen.getByLabelText("Selected Home output")).toHaveTextContent("No replacement output was selected"); });

});
