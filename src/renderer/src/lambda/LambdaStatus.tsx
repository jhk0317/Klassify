import { createContext, useContext, useEffect, useState, type ReactNode } from "react";
import { lambdaStatus } from "../api";
import type { LambdaStatus } from "./types";

const Context = createContext<LambdaStatus | null>(null);

/** Polls GET /v1/lambda every `intervalMs` (5 s) while `enabled`; a failed read keeps the last payload. */
export function LambdaStatusProvider({ enabled = true, intervalMs = 5000, children }: { enabled?: boolean; intervalMs?: number; children: ReactNode }) {
  const [status, setStatus] = useState<LambdaStatus | null>(null);
  useEffect(() => {
    if (!enabled) return;
    let live = true;
    const read = () => lambdaStatus().then((s) => live && setStatus(s)).catch(() => undefined);
    read();
    const t = setInterval(read, intervalMs);
    return () => { live = false; clearInterval(t); };
  }, [enabled, intervalMs]);
  return <Context.Provider value={status}>{children}</Context.Provider>;
}

/** The last status payload; null before the first read or outside a provider. */
export const useLambdaStatus = (): LambdaStatus | null => useContext(Context);
