// @vitest-environment-options {"url": "https://seraph.example.ts.net"}
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { apiFetch } from "../../lib/api";
import { CoachPhonePairing } from "./CoachPhonePairing";

vi.mock("../../lib/api", () => ({ apiFetch: vi.fn() }));

const requests = vi.mocked(apiFetch);
const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200 });
const status = (state: string) => json({ capability_runtime: { seams: [{ domain: "seraph.coach.v1", state }] } });

afterEach(() => {
  cleanup();
  requests.mockReset();
});

describe("Coach phone pairing settings", () => {
  it("makes no pairing request when Coach is off", async () => {
    let finish!: (value: Response) => void;
    requests.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
    render(<CoachPhonePairing ownerSessionId="fixture-session" />);
    expect(requests).toHaveBeenCalledTimes(1);
    expect(String(requests.mock.calls[0][0])).toMatch(/\/api\/runtime\/status$/);
    const response = status("inactive");
    finish(response);
    expect(screen.queryByRole("button", { name: "Pair an iPhone" })).toBeNull();
    expect(requests).toHaveBeenCalledTimes(1);
  });

  it("returns a one-time code and revokes the exact shown pairing", async () => {
    requests.mockResolvedValueOnce(status("active"))
      .mockResolvedValueOnce(json({ pairings: [] }))
      .mockResolvedValueOnce(json({ pairing_id: "pairing-example", label: "iPhone", revoked: false, credential: "fixture-code" }))
      .mockResolvedValueOnce(json({ pairing_id: "pairing-example", label: "iPhone", revoked: true }));
    render(<CoachPhonePairing ownerSessionId="fixture-session" />);
    const pair = await screen.findByRole("button", { name: "Pair an iPhone" });
    // Signing out of the cockpit never unpairs a phone; only revoking it here does.
    expect(screen.getByText(/stays paired until you revoke it here/)).toBeTruthy();
    fireEvent.click(pair);
    const code = await screen.findByRole<HTMLTextAreaElement>("textbox", { name: "One-time pairing code" });
    expect(JSON.parse(code.value)).toEqual({ origin: "https://seraph.example.ts.net", pairing_id: "pairing-example", credential: "fixture-code" });
    fireEvent.click(screen.getByRole("button", { name: "Revoke" }));
    expect(await screen.findByText("No paired iPhones")).toBeTruthy();
    expect(String(requests.mock.calls[3][0])).toMatch(/\/api\/nodes\/pairings\/coach-phone\/pairing-example\/revoke$/);
    expect(screen.queryByRole("textbox", { name: "One-time pairing code" })).toBeNull();
  });
});
