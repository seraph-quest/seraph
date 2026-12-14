import { renderHook, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { coachJournal } from "../lib/coachClient";
import { useCoachPaletteRecords, type CoachPaletteRecordsInputs } from "./useCoachPaletteRecords";

const record = {
  id: "rec-1", title: "Test assumptions", confirmed: 1, type: "principle", status: "active",
  data: "{}", thread_id: null, due_at: null, created_at: 1700000000000, updated_at: 1700000000000,
} as unknown as Awaited<ReturnType<typeof coachJournal.search>>[number];

function inputs(overrides: Partial<CoachPaletteRecordsInputs> = {}): CoachPaletteRecordsInputs {
  return { coachAvailable: true, paletteOpen: true, paletteQuery: "  test  ", attentionOwnerKey: "operator:a:session-1", ...overrides };
}

afterEach(() => vi.restoreAllMocks());

describe("useCoachPaletteRecords", () => {
  it("searches Coach with the trimmed query while the palette is open", async () => {
    const search = vi.spyOn(coachJournal, "search").mockResolvedValue([record]);
    const { result } = renderHook(() => useCoachPaletteRecords(inputs()));
    await waitFor(() => expect(result.current.status).toBe("ready"));
    expect(result.current.value).toEqual([record]);
    expect(search).toHaveBeenCalledTimes(1);
    expect(search.mock.calls[0][0]).toBe("test");
  });

  it("caps the query at 512 characters", async () => {
    const search = vi.spyOn(coachJournal, "search").mockResolvedValue([]);
    renderHook(() => useCoachPaletteRecords(inputs({ paletteQuery: "x".repeat(600) })));
    await waitFor(() => expect(search).toHaveBeenCalledTimes(1));
    expect(search.mock.calls[0][0]).toHaveLength(512);
  });

  it("never searches when Coach is unavailable, the palette is closed or the query is blank", () => {
    const search = vi.spyOn(coachJournal, "search").mockResolvedValue([record]);
    renderHook(() => useCoachPaletteRecords(inputs({ coachAvailable: false })));
    renderHook(() => useCoachPaletteRecords(inputs({ paletteOpen: false })));
    const blank = renderHook(() => useCoachPaletteRecords(inputs({ paletteQuery: "   " })));
    expect(search).not.toHaveBeenCalled();
    expect(blank.result.current.status).toBe("loading");
  });

  it("searches again for a new owner with the same query", async () => {
    const search = vi.spyOn(coachJournal, "search").mockResolvedValue([record]);
    const { rerender } = renderHook((props: CoachPaletteRecordsInputs) => useCoachPaletteRecords(props), { initialProps: inputs() });
    await waitFor(() => expect(search).toHaveBeenCalledTimes(1));
    rerender(inputs({ attentionOwnerKey: "operator:b:session-2" }));
    await waitFor(() => expect(search).toHaveBeenCalledTimes(2));
  });
});
