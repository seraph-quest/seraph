import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { API_URL } from "../../config/constants";
import { TelegramPairingPanel } from "./TelegramPairingPanel";

function response(value: unknown, ok = true, status = 200) {
  return { ok, status, json: async () => value } as Response;
}
const unpaired = { configured: false, pairing_state: "unpaired", transport_mode: "injected_recording", live_transport: false };
const paired = {
  configured: true, pairing_state: "active", operator_id: 42, chat_id: 4242, token_fingerprint: "0123456789ab",
  consent: { telegram_transit: { state: "missing", expires_at: null } }, transport_mode: "injected_recording", live_transport: false,
};
afterEach(() => vi.unstubAllGlobals());

describe("TelegramPairingPanel", () => {
  it("pairs with a write-only token, then grants transit consent over the existing API", async () => {
    const sentinel = "123456:synthetic-bot-token";
    let state: Record<string, unknown> = unpaired;
    const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/api/telegram/pair")) state = paired;
      if (url.endsWith("/api/telegram/consent")) state = { ...paired, consent: { telegram_transit: { state: "active", expires_at: "2026-10-16T00:00:00Z" } } };
      return response(init?.method === "POST" ? { ok: true } : state);
    });
    vi.stubGlobal("fetch", fetch);
    render(<TelegramPairingPanel />);
    expect(await screen.findByText(/Live Telegram delivery is not shipped yet/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Grant transit consent" })).toBeDisabled();
    expect(screen.getByText("Not paired.")).toBeInTheDocument();
    // The card's button opens Details on the pairing fields, then steps aside.
    // (A closed <details> hides its content in a browser; jsdom still lists it.)
    fireEvent.click(screen.getAllByRole("button", { name: "Pair Telegram" })[0]);
    expect(document.querySelector("details")).toHaveProperty("open", true);
    expect(screen.getByLabelText("Telegram user ID")).toHaveFocus();
    fireEvent.change(screen.getByLabelText("Telegram user ID"), { target: { value: "42" } });
    fireEvent.change(screen.getByLabelText("Telegram chat ID"), { target: { value: "4242" } });
    fireEvent.change(screen.getByLabelText("Telegram bot token (write-only)"), { target: { value: sentinel } });
    fireEvent.click(screen.getByRole("button", { name: "Pair Telegram" }));
    expect(await screen.findByText(/fingerprint 0123456789ab/)).toBeInTheDocument();
    const pairCall = fetch.mock.calls.find(([url]) => String(url).endsWith("/api/telegram/pair"))!;
    expect(pairCall[0]).toBe(`${API_URL}/api/telegram/pair`);
    expect(JSON.parse(String(pairCall[1]?.body))).toEqual({ operator_id: 42, chat_id: 4242, bot_token: sentinel });
    expect(screen.getByLabelText("Telegram bot token (write-only)")).toHaveValue("");
    expect(screen.queryByText(sentinel)).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Grant transit consent" }));
    expect(await screen.findByText(/transit consent active until 2026-10-16/)).toBeInTheDocument();
    const consent = fetch.mock.calls.find(([url]) => String(url).endsWith("/api/telegram/consent"))!;
    expect(JSON.parse(String(consent[1]?.body))).toEqual({ boundary: "telegram_transit" });
    await waitFor(() => expect(screen.getByRole("button", { name: "Revoke transit consent" })).toBeEnabled());
  });

  it("rejects non-numeric IDs locally and reports API error codes without losing status", async () => {
    const fetch = vi.fn(async (input: RequestInfo | URL) => String(input).endsWith("/status")
      ? response(paired)
      : response({ detail: { code: "telegram_authority_mismatch" } }, false, 403));
    vi.stubGlobal("fetch", fetch);
    render(<TelegramPairingPanel />);
    await screen.findByText(/fingerprint 0123456789ab/);
    fireEvent.click(screen.getByText("Details"));
    fireEvent.click(screen.getByRole("button", { name: "Re-pair Telegram" }));
    const panel = screen.getByTestId("telegram-pairing-panel");
    expect(await within(panel).findByRole("status")).toHaveTextContent("Enter the numeric Telegram user ID and chat ID.");
    fireEvent.click(screen.getByRole("button", { name: "Grant transit consent" }));
    expect(await screen.findByText(/403 · telegram_authority_mismatch/)).toBeInTheDocument();
    expect(screen.getByText(/fingerprint 0123456789ab/)).toBeInTheDocument();
  });

  it("shows the last typed Telegram control error from status", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => response({ ...paired, last_error: "telegram_control_blocked:channel_capture_origin_changed" })));
    render(<TelegramPairingPanel />);
    expect(await screen.findByTestId("telegram-last-error")).toHaveTextContent(
      "Last Telegram error: telegram control blocked:channel capture origin changed. Review the affected task in Work.");
  });

  it("shows one plain status line and one button, with the form under a closed Details", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => response(unpaired)));
    const { container } = render(<TelegramPairingPanel />);
    expect(await screen.findByText("Not paired.")).toBeInTheDocument();
    const details = container.querySelector("details") as HTMLDetailsElement;
    expect(details.open).toBe(false);
    expect(details).toContainElement(screen.getByLabelText("Telegram user ID"));
    expect(details).toContainElement(screen.getByText(/Live Telegram delivery is not shipped yet/));
  });

  it("asks for the OK to send notices; the card's button opens Details on the consent control", async () => {
    let state: Record<string, unknown> = paired;
    const fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith("/api/telegram/consent")) state = { ...paired, consent: { telegram_transit: { state: "active", expires_at: null } } };
      return response(init?.method === "POST" ? { ok: true } : state);
    });
    vi.stubGlobal("fetch", fetch);
    const { container } = render(<TelegramPairingPanel />);
    expect(await screen.findByText("Paired. Notices need your OK.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Allow notices" }));
    // The card's button gives no consent by itself.
    expect(fetch.mock.calls.filter(([url]) => String(url).endsWith("/api/telegram/consent"))).toHaveLength(0);
    expect((container.querySelector("details") as HTMLDetailsElement).open).toBe(true);
    expect(screen.getByRole("button", { name: "Grant transit consent" })).toHaveFocus();
    expect(screen.queryByRole("button", { name: "Allow notices" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Grant transit consent" }));
    // Delivery is recorded but not live yet, so the card does not claim notices reach Telegram.
    expect(await screen.findByText("Paired and allowed, but Telegram delivery isn't available yet.")).toBeInTheDocument();
    const consent = fetch.mock.calls.filter(([url]) => String(url).endsWith("/api/telegram/consent"));
    expect(consent).toHaveLength(1);
    expect(JSON.parse(String(consent[0][1]?.body))).toEqual({ boundary: "telegram_transit" });
  });

  it("says notices are on only when live delivery exists", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => response({ ...paired, live_transport: true, consent: { telegram_transit: { state: "active", expires_at: null } } })));
    render(<TelegramPairingPanel />);
    expect(await screen.findByText("Paired. Seraph may send you notices.")).toBeInTheDocument();
  });

  it("says when the status can't be read and offers Try again", async () => {
    const fetch = vi.fn(async () => response({ detail: { code: "telegram_unavailable" } }, false, 503));
    vi.stubGlobal("fetch", fetch);
    render(<TelegramPairingPanel />);
    expect(await screen.findByText("Seraph can't read Telegram's status.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Try again for Telegram" }));
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
  });

  it("flags a failed action on the card, amber, with the reason kept under Details", async () => {
    const live = { ...paired, consent: { telegram_transit: { state: "active", expires_at: null } }, live_transport: true };
    vi.stubGlobal("fetch", vi.fn(async (_url: string, init?: RequestInit) => (init?.method ?? "GET") === "GET"
      ? response(live)
      : response({ detail: { code: "telegram_unavailable" } }, false, 503)));
    const { container } = render(<TelegramPairingPanel />);
    expect(await screen.findByText("Paired. Seraph may send you notices.")).toBeInTheDocument();
    expect(container.querySelector("[data-tone]")).toHaveAttribute("data-tone", "good");
    fireEvent.click(screen.getByLabelText("Telegram details"));
    fireEvent.click(screen.getByRole("button", { name: "Revoke transit consent" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Revoke transit consent" })).toBeEnabled());
    fireEvent.click(screen.getByLabelText("Telegram details"));
    expect(await screen.findByText("That didn't work. The reason is under Details.")).toBeInTheDocument();
    expect(container.querySelector("[data-tone]")).toHaveAttribute("data-tone", "warn");
  });
});
