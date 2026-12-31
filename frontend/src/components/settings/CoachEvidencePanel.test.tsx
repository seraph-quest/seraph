import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import { apiFetch } from "../../lib/api";
import { CoachEvidencePanel } from "./CoachEvidencePanel";

vi.mock("../../lib/api", () => ({ apiFetch: vi.fn() }));

const response = (value: unknown, status = 200) =>
  new Response(JSON.stringify(value), { status });
const runtime = (state: string, owner_kind: "cordis" | "native" = "cordis") => response({
  capability_runtime: { seams: [{ domain: "seraph.coach.v1", state, owner_kind }] },
});
const defaults = { goals: false, work: false, daily_briefing: false, end_of_day_report: false, calendar: false };

beforeEach(() => vi.mocked(apiFetch).mockReset());

it("does not fetch Coach evidence settings while Coach is off", async () => {
  const fetch = vi.mocked(apiFetch).mockResolvedValueOnce(runtime("off"));
  const view = render(<CoachEvidencePanel />);
  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
  expect(fetch.mock.calls[0][0]).toMatch(/\/api\/runtime\/status$/);
  expect(view.container).toBeEmptyDOMElement();
});

it("toggles one source at a time and shows the confirmed response", async () => {
  const fetch = vi.mocked(apiFetch).mockResolvedValueOnce(runtime("active"))
    .mockResolvedValueOnce(response(defaults))
    .mockResolvedValueOnce(response({ ...defaults, calendar: true }))
    .mockResolvedValueOnce(response(defaults));

  render(<CoachEvidencePanel />);
  const calendar = await screen.findByRole("checkbox", { name: "Calendar busy time" });
  expect(calendar).not.toBeChecked();
  fireEvent.click(calendar);
  await waitFor(() => expect(calendar).toBeChecked());
  expect(screen.getByRole("checkbox", { name: "Work board" })).not.toBeChecked();
  expect(fetch.mock.calls[2][0]).toMatch(/\/evidence\/settings\/calendar$/);
  expect(fetch.mock.calls[2][1]).toMatchObject({ method: "PUT", body: '{"enabled":true}' });

  fireEvent.click(calendar);
  await waitFor(() => expect(calendar).not.toBeChecked());
  expect(fetch.mock.calls[3][1]).toMatchObject({ method: "PUT", body: '{"enabled":false}' });
});

it("does not present an unconfirmed setting after a failed write", async () => {
  vi.mocked(apiFetch).mockResolvedValueOnce(runtime("active"))
    .mockResolvedValueOnce(response(defaults)).mockResolvedValueOnce(response({}, 503));
  render(<CoachEvidencePanel />);
  fireEvent.click(await screen.findByRole("checkbox", { name: "Calendar busy time" }));
  expect(await screen.findByText(/could not confirm the change/i)).toBeInTheDocument();
  expect(screen.queryByRole("checkbox")).toBeNull();
});

it("loads Coach evidence settings when Coach is active under native ownership", async () => {
  vi.mocked(apiFetch).mockResolvedValueOnce(runtime("active", "native"))
    .mockResolvedValueOnce(response(defaults));
  render(<CoachEvidencePanel />);
  expect(await screen.findByRole("checkbox", { name: "Calendar busy time" })).not.toBeChecked();
});