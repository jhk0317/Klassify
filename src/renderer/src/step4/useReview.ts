import { useCallback, useEffect, useRef, useState } from "react";
import { getReview, type ReviewQueue } from "../api";

const EVERY = 5000;

/** The review queue of an experiment, polled with chained timeouts while mounted. */
export function useReview(expId: string) {
  const [queue, setQueue] = useState<ReviewQueue | null>(null);
  const [error, setError] = useState(false);
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const live = useRef(true);
  const seq = useRef(0);

  const refresh = useCallback(async (): Promise<ReviewQueue | null> => {
    clearTimeout(timer.current);
    const mine = ++seq.current; // a newer request makes this one stale
    let got: ReviewQueue | null = null;
    try {
      got = await getReview(expId);
      if (!live.current || mine !== seq.current) return null;
      setQueue(got);
      setError(false);
    } catch {
      if (!live.current || mine !== seq.current) return null;
      setError(true);
    }
    clearTimeout(timer.current);
    timer.current = setTimeout(() => void refresh(), EVERY);
    return got;
  }, [expId]);

  useEffect(() => {
    live.current = true;
    setQueue(null);
    void refresh();
    return () => {
      live.current = false;
      clearTimeout(timer.current);
    };
  }, [refresh]);

  return { queue, error, refresh };
}
