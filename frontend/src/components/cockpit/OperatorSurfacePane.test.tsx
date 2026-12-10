import { renderHook } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { useLatestCallbacks, useOperatorSurfaceState } from "./OperatorSurfacePane";

describe("useLatestCallbacks", () => {
  it("keeps each wrapper stable across renders and calls the latest callback", () => {
    const first = vi.fn((value: string) => `first ${value}`);
    const second = vi.fn((value: string) => `second ${value}`);
    const { result, rerender } = renderHook(
      ({ run }: { run: (value: string) => string }) => useLatestCallbacks({ run }),
      { initialProps: { run: first } },
    );
    const initial = result.current;

    rerender({ run: second });

    expect(result.current).toBe(initial);
    expect(result.current.run).toBe(initial.run);
    expect(result.current.run("call")).toBe("second call");
    expect(second).toHaveBeenCalledWith("call");
    expect(first).not.toHaveBeenCalled();
  });
});

describe("useOperatorSurfaceState", () => {
  it("keeps the same object until a value changes", () => {
    const { result, rerender } = renderHook(() => useOperatorSurfaceState());
    const initial = result.current;

    rerender();

    expect(result.current).toBe(initial);
    expect(initial.operatorControlPlane).toBeNull();
    expect(initial.browserWorkbenchCapture).toBe("extract");
  });
});
