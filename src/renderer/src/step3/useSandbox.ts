import { useEffect, useState } from "react";
import { getSandbox, type Sandbox } from "../api";

const EVERY = 2000;

/** The sandbox state while a batch is held for it: polled every 2 s during a prepare, read once when it failed. The last
 *  good payload stays when a request fails. */
export function useSandbox(code: string | null): Sandbox | null {
  const [sandbox, setSandbox] = useState<Sandbox | null>(null);
  const watch = code === "sandbox_prep" || code === "sandbox_prep_failed";
  const poll = code === "sandbox_prep";
  useEffect(() => {
    if (!watch) return;
    let live = true;
    const load = () => { getSandbox().then((s) => { if (live) setSandbox(s); }, () => undefined); };
    load();
    const timer = poll ? setInterval(load, EVERY) : undefined;
    return () => { live = false; clearInterval(timer); };
  }, [watch, poll]);
  return sandbox;
}
