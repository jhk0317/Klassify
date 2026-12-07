import type { EngineState } from "../../../preload/bridge";
import { StatusMark } from "../ui/StatusMark";
import ko from "../copy/ko";
import { useEngineState } from "./useEngineState";

function message(s: EngineState): string | null {
  if (s.state === "starting") return ko.engine.starting;
  if (s.state === "restarting") return ko.engine.restarting;
  if (s.state !== "failed") return null;
  if (s.kind === "python_missing") return ko.engine.pythonMissing;
  if (s.kind === "python_too_old") return ko.engine.pythonTooOld(s.detail ?? "");
  if (s.kind === "bundle_damaged") return ko.engine.bundleDamaged;
  return ko.engine.failed;
}

/** Shown only while the engine is not ready. */
export function EngineBanner() {
  const state = useEngineState();
  const text = state && message(state);
  if (!text) return null;
  const showDetail = state?.state === "failed" && state.kind !== "python_missing" && state.kind !== "python_too_old" && state.kind !== "bundle_damaged" && state.detail;
  const failed = state?.state === "failed";
  return (
    <div className={failed ? "banner sig" : "banner"} role={failed ? "alert" : "status"}>
      <StatusMark tone={failed ? "fail" : "running"}>{text}</StatusMark>
      {showDetail && <pre className="code">{state.detail}</pre>}
    </div>
  );
}
