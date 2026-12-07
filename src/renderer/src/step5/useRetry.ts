import { useRef, useState } from "react";
import { ApiError, startRetry, type RetryKind } from "../api";
import ko from "../copy/ko";
import { navigate } from "../routes";

/** Starts a retry batch, then goes to step 3 to watch it. One request at a time per button; a failure is said in words. */
export function useRetry(expId: string) {
  const [busy, setBusy] = useState<string | null>(null);
  const [message, setMessage] = useState("");
  const active = useRef(false); // set at once, so a second click in the same tick is refused too

  async function run(endpointId: string, kind: RetryKind) {
    if (active.current) return;
    active.current = true;
    setBusy(`${endpointId}:${kind}`);
    setMessage("");
    try {
      await startRetry(expId, endpointId, kind);
      navigate(`#/experiments/${expId}/3`);
    } catch (e) {
      const fail = ko.report.retryFail;
      setMessage(e instanceof ApiError ? fail[e.code] ?? fail.other : fail.other);
    } finally {
      active.current = false;
      setBusy(null);
    }
  }
  return { busy, message, run };
}
export type Retry = ReturnType<typeof useRetry>;
