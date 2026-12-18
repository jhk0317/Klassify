// What main does before the app quits: ask the engine's quit plan, then keep, terminate or cancel.
import ko from "../renderer/src/copy/ko";
import { dollars } from "../renderer/src/lambda/money";
import type { EngineCall } from "./ipc";

const DASHBOARD_URL = "https://cloud.lambdalabs.com/instances";
/** The engine answers a terminate within 10 s (QUIT_WAIT); main waits two seconds longer. */
const TERMINATE_WAIT_MS = 12_000;

export interface QuitDeps {
  engine: EngineCall | null;
  showMessageBox(opts: {
    type?: "info" | "warning";
    message: string;
    detail?: string;
    buttons: string[];
    defaultId: number;
    cancelId: number;
  }): Promise<{ response: number }>;
  notify(title: string, body: string): void;
  openExternal(url: string): Promise<void>;
  /** How long the quit plan may take before the app quits without it. */
  timeoutMs: number;
}

interface QuitPlan {
  action: "none" | "terminate" | "ask";
  gpu: string | null;
  cents_per_hour: number;
  spent_cents: number;
  watchdog: boolean;
  watchdog_hours: number | null;
}

const q = ko.lambda.quit;

function within<T>(p: Promise<T>, ms: number): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error("timeout")), ms);
    p.then(
      (v) => {
        clearTimeout(timer);
        resolve(v);
      },
      (e) => {
        clearTimeout(timer);
        reject(e);
      },
    );
  });
}

async function fetchPlan(deps: QuitDeps): Promise<QuitPlan | null> {
  if (!deps.engine) return null;
  try {
    const r = await within(deps.engine("GET", "/v1/lambda/quit-plan"), deps.timeoutMs);
    return r.status === 200 && r.json ? (r.json as QuitPlan) : null;
  } catch {
    return null;
  }
}

/** A notification is only news: one that cannot be shown never stops the terminate or the quit (M4). */
function tell(deps: QuitDeps, body: string): void {
  try {
    deps.notify(ko.app.name, body);
  } catch {
    // Quitting goes on without it.
  }
}

async function terminate(deps: QuitDeps, systemShutdown: boolean): Promise<void> {
  tell(deps, q.terminating);
  let ok = false;
  try {
    const r = await within(deps.engine!("POST", "/v1/lambda/quit", { action: "terminate" }), TERMINATE_WAIT_MS);
    ok = r.status === 200 && (r.json as { ok?: boolean } | null)?.ok === true;
  } catch {
    ok = false;
  }
  if (ok) return;
  if (systemShutdown) {
    tell(deps, q.failed);
    return;
  }
  const box = await deps.showMessageBox({
    type: "warning",
    message: q.failed,
    buttons: [q.openDashboard, q.close],
    defaultId: 0,
    cancelId: 1,
  });
  if (box.response === 0) {
    try {
      await deps.openExternal(DASHBOARD_URL);
    } catch {
      // Quitting goes on whether or not the browser opened.
    }
  }
}

async function keep(deps: QuitDeps): Promise<void> {
  try {
    await within(deps.engine!("POST", "/v1/lambda/quit", { action: "keep" }), TERMINATE_WAIT_MS);
  } catch {
    // The result is ignored; the app quits anyway.
  }
}

export async function runQuitFlow(deps: QuitDeps, opts: { systemShutdown: boolean }): Promise<"quit" | "cancel"> {
  const plan = await fetchPlan(deps);
  if (!plan || plan.action === "none") return "quit";
  if (plan.action === "terminate") {
    await terminate(deps, opts.systemShutdown);
    return "quit";
  }
  if (plan.action !== "ask") return "quit";
  if (opts.systemShutdown) {
    await keep(deps);
    return "quit";
  }
  const box = await deps.showMessageBox({
    type: "warning",
    message: q.keepTitle,
    detail: `${q.keepBody(plan.gpu ?? "", dollars(plan.cents_per_hour), dollars(plan.spent_cents))}\n${q.watchdogLine(plan)}`,
    buttons: [q.keep, q.terminate, q.cancel],
    defaultId: 0,
    cancelId: 2,
  });
  if (box.response === 2) return "cancel";
  if (box.response === 1) await terminate(deps, false);
  else await keep(deps);
  return "quit";
}

/**
 * powerMonitor's shutdown (M5): mark it first, so the quit flow it starts never shows a dialog the shutdown would not
 * wait for, even when the event cannot be held; then hold the shutdown where the platform allows it, and quit.
 */
export function onSystemShutdown(
  e: { preventDefault?(): void } | undefined,
  markShutdown: () => void,
  quit: () => void,
): void {
  markShutdown();
  try {
    e?.preventDefault?.();
  } catch {
    // The quit flow runs either way.
  }
  quit();
}

/** Sleep and wake go to the engine without waiting; a failure here never matters. */
export function postPower(engine: EngineCall | null, event: "suspend" | "resume"): void {
  if (!engine) return;
  try {
    engine("POST", "/v1/lambda/power", { event }).catch(() => {});
  } catch {
    // Never throws into the power handler.
  }
}
