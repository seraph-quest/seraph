import { act, fireEvent, render, renderHook, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { useWebSocket } from "../hooks/useWebSocket";
import { InterfaceDomainBlockBanner } from "./InterfaceDomainBlockBanner";
import { INTERFACE_DOMAIN_BLOCKED_EVENT, parseInterfaceDomainBlock } from "../lib/interfaceDomainBlock";

const block = (domain: string, code: string, state = "blocked", recovery = "Restart with the local profile.") =>
  parseInterfaceDomainBlock(503, { detail: { code, automatic_retry: false, recovery_action: "select_cockpit_profile",
    domain, state, recovery } })!;

it("renders nothing until an interface reports a typed block", () => {
  const { container } = render(<InterfaceDomainBlockBanner />);
  expect(container).toBeEmptyDOMElement();
});

it("renders each blocked interface with the server's state, reason and fix (#1208)", () => {
  render(<InterfaceDomainBlockBanner />);
  act(() => {
    window.dispatchEvent(new CustomEvent(INTERFACE_DOMAIN_BLOCKED_EVENT, { detail: block("seraph.http.v1", "interface_bundle_not_selected") }));
    window.dispatchEvent(new CustomEvent(INTERFACE_DOMAIN_BLOCKED_EVENT, { detail: block("seraph.settings.v1", "interface_owner_draining", "draining", "Finish the owner transition.") }));
  });
  const banner = screen.getByRole("alert", { name: "Interface unavailable" });
  expect(banner).toHaveTextContent("Cockpit API unavailable: blocked · interface_bundle_not_selected · fix: Restart with the local profile.");
  expect(banner).toHaveTextContent("Settings unavailable: draining · interface_owner_draining · fix: Finish the owner transition.");
  // The latest block for a domain replaces the earlier one.
  act(() => { window.dispatchEvent(new CustomEvent(INTERFACE_DOMAIN_BLOCKED_EVENT, { detail: block("seraph.http.v1", "cordis_boot_proof_missing") })); });
  expect(banner).toHaveTextContent("Cockpit API unavailable: blocked · cordis_boot_proof_missing");
  expect(banner).not.toHaveTextContent("interface_bundle_not_selected");
  fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
  expect(screen.queryByRole("alert", { name: "Interface unavailable" })).toBeNull();
});

it("renders a blocked live chat connection from its WebSocket close (#1208)", async () => {
  const { announceWebSocketClose } = await import("../lib/interfaceDomainBlock");
  render(<InterfaceDomainBlockBanner />);
  act(() => { announceWebSocketClose(1013, "interface_blocked"); });
  expect(screen.getByRole("alert", { name: "Interface unavailable" })).toHaveTextContent(
    "Live chat connection unavailable: blocked · interface_blocked · fix: Open Settings, Diagnostics, Cordis runtime host");
});

it("shows one management-only strip that cannot be dismissed, with the server's fix (#1210)", async () => {
  const { announceWebSocketClose } = await import("../lib/interfaceDomainBlock");
  render(<InterfaceDomainBlockBanner />);
  const recovery = "Seraph is running management-only because its Cordis runtime is not available (node_missing). Fix: install Node.";
  act(() => {
    announceWebSocketClose(1013, "interface_blocked");
    window.dispatchEvent(new CustomEvent(INTERFACE_DOMAIN_BLOCKED_EVENT, { detail: block("seraph.http.v1", "management_only_node_missing", "blocked", recovery) }));
    window.dispatchEvent(new CustomEvent(INTERFACE_DOMAIN_BLOCKED_EVENT, { detail: block("seraph.settings.v1", "management_only_node_missing", "blocked", recovery) }));
  });
  const banner = screen.getByRole("alert", { name: "Seraph is management-only" });
  expect(banner).toHaveTextContent(recovery);
  // One strip: neither the generic live-chat text nor a second copy of the same fix.
  expect(screen.getAllByRole("alert")).toHaveLength(1);
  expect(banner).not.toHaveTextContent("Live chat connection");
  expect(screen.getAllByText(recovery)).toHaveLength(1);
  expect(screen.queryByRole("button", { name: "Dismiss" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Reconnect" })).toBeNull();
  expect(screen.getByRole("button", { name: "Reload" })).toBeInTheDocument();
});

it("offers one Reconnect for a blocked live chat connection, never an automatic retry (#1352)", async () => {
  const { announceWebSocketClose, INTERFACE_DOMAIN_RETRY_EVENT } = await import("../lib/interfaceDomainBlock");
  const retries: string[] = [];
  const onRetry = (event: Event) => retries.push((event as CustomEvent<string>).detail);
  window.addEventListener(INTERFACE_DOMAIN_RETRY_EVENT, onRetry);
  try {
    render(<InterfaceDomainBlockBanner />);
    act(() => {
      window.dispatchEvent(new CustomEvent(INTERFACE_DOMAIN_BLOCKED_EVENT, { detail: block("seraph.http.v1", "interface_owner_draining", "draining") }));
    });
    expect(screen.queryByRole("button", { name: "Reconnect" })).toBeNull();
    act(() => { announceWebSocketClose(1013, "interface_blocked"); });
    expect(retries).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: "Reconnect" }));
    expect(retries).toEqual(["seraph.websocket.v1"]);
    const banner = screen.getByRole("alert", { name: "Interface unavailable" });
    expect(banner).not.toHaveTextContent("Live chat connection");
    expect(banner).toHaveTextContent("Cockpit API unavailable: draining · interface_owner_draining");
  } finally {
    window.removeEventListener(INTERFACE_DOMAIN_RETRY_EVENT, onRetry);
  }
});

it("Dismiss never strands a blocked live connection: it asks for one retry (#1396 review B2)", async () => {
  const { announceWebSocketClose, INTERFACE_DOMAIN_RETRY_EVENT } = await import("../lib/interfaceDomainBlock");
  const retries: string[] = [];
  const onRetry = (event: Event) => retries.push((event as CustomEvent<string>).detail);
  window.addEventListener(INTERFACE_DOMAIN_RETRY_EVENT, onRetry);
  try {
    render(<InterfaceDomainBlockBanner />);
    // Dismissing a block that is not the live connection retries nothing.
    act(() => {
      window.dispatchEvent(new CustomEvent(INTERFACE_DOMAIN_BLOCKED_EVENT, { detail: block("seraph.http.v1", "interface_owner_draining", "draining") }));
    });
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(retries).toEqual([]);
    act(() => { announceWebSocketClose(1013, "interface_blocked"); });
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(retries).toEqual(["seraph.websocket.v1"]);
    expect(screen.queryByRole("alert", { name: "Interface unavailable" })).toBeNull();
  } finally {
    window.removeEventListener(INTERFACE_DOMAIN_RETRY_EVENT, onRetry);
  }
});

it("Dismiss after a blocked close brings live chat back once the interface serves again (#1396 review B2)", async () => {
  const store = await import("../stores/chatStore");
  const instances: { readyState: number; onopen: (() => void) | null;
    onclose: ((event: { code: number; reason: string }) => void) | null }[] = [];
  class MockWebSocket {
    static OPEN = 1;
    static CLOSED = 3;
    readyState = 0;
    onopen: (() => void) | null = null;
    onmessage: ((event: { data: string }) => void) | null = null;
    onclose: ((event: { code: number; reason: string }) => void) | null = null;
    onerror: (() => void) | null = null;
    constructor(_url: string) { instances.push(this); }
    send() {}
    close() { this.readyState = MockWebSocket.CLOSED; }
  }
  const original = store.useChatStore.getState();
  store.useChatStore.setState({
    fetchProfile: vi.fn(async () => {}), fetchToolRegistry: vi.fn(async () => {}),
    restoreLastSession: vi.fn(async () => {}),
  });
  vi.stubGlobal("WebSocket", MockWebSocket);
  try {
    render(<InterfaceDomainBlockBanner />);
    const { unmount } = renderHook(() => useWebSocket());
    await act(async () => { instances[0].readyState = 1; instances[0].onopen?.(); });
    // A successful WebSocket-domain transition still closes the open socket (it began under the old owner).
    await act(async () => {
      instances[0].readyState = 3;
      instances[0].onclose?.({ code: 1013, reason: "interface_blocked" });
    });
    expect(store.useChatStore.getState().connectionStatus).toBe("disconnected");
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(instances).toHaveLength(2);
    await act(async () => { instances[1].readyState = 1; instances[1].onopen?.(); });
    expect(store.useChatStore.getState().connectionStatus).toBe("connected");
    expect(screen.queryByRole("alert", { name: "Interface unavailable" })).toBeNull();
    unmount();
  } finally {
    store.useChatStore.setState({ fetchProfile: original.fetchProfile, fetchToolRegistry: original.fetchToolRegistry,
      restoreLastSession: original.restoreLastSession });
    vi.unstubAllGlobals();
  }
});
