import { useEffect, useState } from "react";

type ReadState<T> =
  | { status: "loading" | "error"; value?: never; error?: unknown }
  | { status: "ready"; value: T; error?: never };

export function useCoachRead<T>(load: ((signal: AbortSignal) => Promise<T>) | null, revision: number): ReadState<T> {
  const [snapshot, setSnapshot] = useState<{ load: typeof load; revision: number; result: ReadState<T> }>();
  useEffect(() => {
    if (!load) return;
    const controller = new AbortController();
    void load(controller.signal).then(
      (value) => {
        if (!controller.signal.aborted) setSnapshot({ load, revision, result: { status: "ready", value } });
      },
      (error: unknown) => {
        if (!controller.signal.aborted) setSnapshot({ load, revision, result: { status: "error", error } });
      },
    );
    return () => controller.abort();
  }, [load, revision]);
  return snapshot?.load === load && snapshot.revision === revision
    ? snapshot.result
    : { status: "loading" };
}
