import { useCallback, useEffect, useRef, useState } from "react";
import { getAgentDojo, type AgentDojoView } from "../api";

const FAST = 2000;
const SLOW = 10000;

/** Fast while jobs are going, waiting for the environment, or the environment is being installed. */
export const delayFor = (view: AgentDojoView | null | undefined) =>
  view && (view.run?.status === "running" || view.run?.status === "waiting_env" || view.env?.state === "installing") ? FAST : SLOW;

/** An experiment's AgentDojo view, polled with chained timeouts; the last good view stays when a request fails. */
export function useAgentDojo(expId: string) {
  const [view, setView] = useState<AgentDojoView | null>(null);
  const [error, setError] = useState(false);
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const live = useRef(true);
  const latest = useRef<AgentDojoView | null>(null);
  const seq = useRef(0);

  const refresh = useCallback(async () => {
    clearTimeout(timer.current);
    const mine = ++seq.current;
    try {
      const next = await getAgentDojo(expId);
      if (!live.current || mine !== seq.current) return;
      latest.current = next;
      setView(next);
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
    setView(null);
    void refresh();
    return () => {
      live.current = false;
      clearTimeout(timer.current);
    };
  }, [refresh]);

  return { view, error, refresh };
}
