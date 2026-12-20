// @vitest-environment-options {"url": "https://jupyter.tail123.ts.net"}
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { apiFetch } from "../../lib/api";
import { DesktopDaemonPairing, buildSetupCommand, desktopDaemonOrigin, shellQuote } from "./DesktopDaemonPairing";

vi.mock("../../lib/api", () => ({ apiFetch: vi.fn() }));

const requests = vi.mocked(apiFetch);
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

afterEach(() => {
  cleanup();
  requests.mockReset();
  vi.restoreAllMocks();
});

describe("DesktopDaemonPairing settings", () => {
  it("quotes credentials safely in the two-line setup command", () => {
    const cmd = buildSetupCommand("https://jupyter.tail123.ts.net", {
      device_id: "mac-abc123",
      pairing_id: "pairing-xyz",
      credential: "sec'ret$1",
    });
    expect(shellQuote("sec'ret$1")).toBe("'sec'\\''ret$1'");
    expect(cmd).toBe(
      "mkdir -p ~/.seraph && printf '%s' 'sec'\\''ret$1' > ~/.seraph/edge-credential && chmod 600 ~/.seraph/edge-credential\n" +
        "SERAPH_EDGE_DEVICE_ID='mac-abc123' SERAPH_EDGE_PAIRING_ID='pairing-xyz' SERAPH_EDGE_CREDENTIAL_FILE=\"$HOME/.seraph/edge-credential\" ./daemon/run.sh --url 'https://jupyter.tail123.ts.net' --ocr --verbose",
    );
  });

  it("disables pairing until initial load finishes, pairs, copies, clears on blur, and revokes", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });

    let finishInitialGet!: (res: Response) => void;
    requests
      .mockReturnValueOnce(new Promise((resolve) => { finishInitialGet = resolve; }))
      .mockResolvedValueOnce(
        json({
          device_id: "mac-111122223333",
          pairing_id: "pairing-aaaabbbbccccdddd",
          label: "Mac",
          revoked: false,
          credential: "edge-secret-value",
        }),
      )
      .mockResolvedValueOnce(
        json({
          device_id: "mac-111122223333",
          pairing_id: "pairing-aaaabbbbccccdddd",
          revoked: true,
        }),
      );

    render(<DesktopDaemonPairing ownerSessionId="session-1" />);
    const initialBtn = screen.getByRole("button", { name: "Pair a Mac" });
    expect(initialBtn).toBeDisabled();

    finishInitialGet(json({ pairings: [] }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Pair a Mac" })).not.toBeDisabled());

    fireEvent.click(screen.getByRole("button", { name: "Pair a Mac" }));

    const textbox = await screen.findByRole<HTMLTextAreaElement>("textbox", { name: "Mac setup command" });
    expect(textbox).toHaveAttribute("autocomplete", "off");
    expect(textbox).toHaveAttribute("spellcheck", "false");
    expect(textbox.value).toContain("edge-secret-value");
    expect(textbox.value).toContain("./daemon/run.sh --url 'https://jupyter.tail123.ts.net' --ocr --verbose");

    fireEvent.click(screen.getByRole("button", { name: "Copy setup command" }));
    expect(writeText).toHaveBeenCalledWith(textbox.value);
    expect(await screen.findByRole("button", { name: "Copied" })).toBeTruthy();

    fireEvent(window, new Event("blur"));
    expect(screen.queryByRole("textbox", { name: "Mac setup command" })).toBeNull();
    expect(screen.getByRole("button", { name: "Re-pair Mac" })).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Revoke" }));
    expect(await screen.findByText("No Mac paired yet.")).toBeTruthy();
    expect(String(requests.mock.calls[2][0])).toMatch(/\/api\/nodes\/pairings\/desktop-daemon\/revoke$/);
  });

  it("clears previous credential on failed re-pair, Hide command, and ownerSessionId change", async () => {
    requests
      .mockResolvedValueOnce(json({ pairings: [] }))
      .mockResolvedValueOnce(
        json({
          device_id: "mac-1",
          pairing_id: "pairing-1",
          label: "Mac",
          revoked: false,
          credential: "first-secret",
        }),
      )
      .mockResolvedValueOnce(json({ detail: { code: "revision_conflict" } }, 409))
      .mockResolvedValueOnce(
        json({
          device_id: "mac-2",
          pairing_id: "pairing-2",
          label: "Mac",
          revoked: false,
          credential: "second-secret",
        }),
      )
      .mockResolvedValueOnce(json({ pairings: [] }));

    const { rerender } = render(<DesktopDaemonPairing ownerSessionId="session-a" />);
    await waitFor(() => expect(screen.getByRole("button", { name: "Pair a Mac" })).not.toBeDisabled());

    fireEvent.click(screen.getByRole("button", { name: "Pair a Mac" }));
    expect(await screen.findByRole("textbox", { name: "Mac setup command" })).toBeTruthy();

    // Failed re-pair must clear the prior one-time command immediately.
    fireEvent.click(screen.getByRole("button", { name: "Re-pair Mac" }));
    await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("revision_conflict"));
    expect(screen.queryByRole("textbox", { name: "Mac setup command" })).toBeNull();

    // Hide command hides the shown command cleanly.
    fireEvent.click(screen.getByRole("button", { name: "Re-pair Mac" }));
    expect(await screen.findByRole("textbox", { name: "Mac setup command" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Hide command" }));
    expect(screen.queryByRole("textbox", { name: "Mac setup command" })).toBeNull();

    // Session change clears any visible credential.
    rerender(<DesktopDaemonPairing ownerSessionId="session-b" />);
    expect(screen.queryByRole("textbox", { name: "Mac setup command" })).toBeNull();
  });

  it("blocks pairing on non-Tailscale non-loopback origins and normalizes trailing dots", async () => {
    const trailingDotSpy = vi.spyOn(window, "location", "get").mockReturnValue({
      ...window.location,
      href: "https://jupyter.tail123.ts.net./",
    } as Location);
    expect(desktopDaemonOrigin()).toBe("https://jupyter.tail123.ts.net");
    trailingDotSpy.mockRestore();

    const invalidTailscaleSpy = vi.spyOn(window, "location", "get").mockReturnValue({
      ...window.location,
      href: "https://jupyter.-bad.ts.net/",
    } as Location);
    expect(desktopDaemonOrigin()).toBeNull();
    invalidTailscaleSpy.mockRestore();

    const locationSpy = vi.spyOn(window, "location", "get").mockReturnValue({
      ...window.location,
      href: "https://evil.example.com/settings",
    } as Location);

    expect(desktopDaemonOrigin()).toBeNull();
    requests.mockResolvedValueOnce(json({ pairings: [] }));
    render(<DesktopDaemonPairing ownerSessionId="session-2" />);
    expect(await screen.findByText(/Open Seraph over Tailscale HTTPS/)).toBeTruthy();
    expect(screen.getByRole("button", { name: "Pair a Mac" })).toBeDisabled();

    locationSpy.mockRestore();
  });
});
