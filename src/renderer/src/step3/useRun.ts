import { useCallback, useEffect, useRef, useState } from "react";
import { getRun, type RunView } from "../api";

const FAST = 2000;
const SLOW = 10000;

export const judgingCount = (run: RunView | null | undefined) =>
  run ? run.models.reduce((n, m) => n + Object.values(m.cells).filter(([state]) => state === "judging").length, 0) : 0;

/** Fast while runs are going or judgements are still coming in. */
export const delayFor = (run: RunView | null | undefined) =>
  run && (run.status === "queued" || run.status === "running" || judgingCount(run) > 0) ? FAST : SLOW;

/** Keep the previous objects of a model or the layout when nothing in them changed, so memoised blocks skip work. */
function reuse(prev: RunView | null, next: RunView): RunView {
  if (!prev) return next;
  const same = <T,>(a: T, b: T) => JSON.stringify(a) === JSON.stringify(b);
  const models = next.models.map((m) => {
    const old = prev.models.find((p) => p.endpoint_id === m.endpoint_id);
    return old && same(old, m) ? old : m;
  });
  return { ...next, models, layout: same(prev.layout, next.layout) ? prev.layout : next.layout };
}

/** The run view of an experiment, polled with chained timeouts (2 s while queued, running or judging, 10 s otherwise). */
export function useRun(expId: string) {
  const [run, setRun] = useState<RunView | null>(null);
  const [error, setError] = useState<boolean>(false);
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const live = useRef(true);
  const latest = useRef<RunView | null>(null);
  const seq = useRef(0);

  const refresh = useCallback(async () => {
    clearTimeout(timer.current);
    const mine = ++seq.current;
    try {
      const next = await getRun(expId);
      if (!live.current || mine !== seq.current) return;
      latest.current = reuse(latest.current, next);
      setRun(latest.current);
      setError(false);
    } catch {
      if (!live.current || mine !== seq.current) return;
      setError(true);
    }
    clearTimeout(timer.current);
    timer.current = setTimeout(refresh, delayFor(latest.current));
  }, [expId]);

  useEffect(() => {
    live.current = true;
    latest.current = null;
    setRun(null);
    void refresh();
    return () => {
      live.current = false;
      clearTimeout(timer.current);
    };
  }, [refresh]);

  return { run, error, refresh };
}
