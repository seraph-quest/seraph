import { act, fireEvent, render, screen } from "@testing-library/react";
import { expect, it } from "vitest";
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
