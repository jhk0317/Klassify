import { useEffect, useRef, useState } from "react";
import { ApiError, controlBatch, type BatchAction, type RunView } from "../api";
import ko from "../copy/ko";
import { dollars, money } from "../lambda/money";
import { Button } from "../ui/Button";

const r = ko.run;

export function duration(seconds: number): string {
  const mins = Math.max(1, Math.round(seconds / 60));
  if (mins < 60) return r.minutes(mins);
  const h = Math.floor(mins / 60), m = mins % 60;
  return m === 0 ? r.hoursOnly(h) : r.hours(h, m);
}

export function RunFooter({ run, refresh }: { run: RunView; refresh: () => Promise<void> }) {
  const [asking, setAsking] = useState(false);
  const [failed, setFailed] = useState<string | null>(null);
  const [busy, setBusy] = useState(false); // a request is in flight
  const trigger = useRef<HTMLButtonElement>(null);
  const confirm = useRef<HTMLButtonElement>(null);
  const moveFocus = useRef(false); // set when the person opened or dismissed the prompt, not when the run ended
  const { progress, spend } = run;
  const active = run.status === "queued" || run.status === "running";
  const paused = run.status === "paused";
  // Waiting behind a GPU hold, it goes back to the queue by itself: it can be paused, never resumed ahead (M6).
  const waitingTurn = paused && run.note_code === "lambda_queue";
  const confirming = asking && (active || paused);

  // The prompt does not outlive a run that is neither going nor paused, and does not come back when the status turns
  // active again.
  useEffect(() => {
    if (!active && !paused) setAsking(false);
  }, [active, paused]);

  useEffect(() => {
    if (!moveFocus.current) return;
    moveFocus.current = false;
    (confirming ? confirm : trigger).current?.focus();
  }, [confirming]);

  function ask(value: boolean) {
    moveFocus.current = true;
    setAsking(value);
  }

  async function act(action: BatchAction) {
    if (busy) return;
    setFailed(null);
    setBusy(true);
    try {
      await controlBatch(run.batch_id ?? "", action);
    } catch (e) {
      const code = action === "resume" && e instanceof ApiError ? e.code : null;
      setFailed(code === "docker_off" ? r.dockerOff : code === "gpu_turn" ? ko.lambda.reasons.gpu_turn : ko.errors.generic);
    }
    setAsking(false);
    setBusy(false);
    await refresh();
  }

  return (
    <>
      <footer className="run-foot">
        <span className="run-foot-progress">
          <span><b>{progress.done}</b> {r.progressOf(progress.total)}</span>
          <span className="run-bar" role="progressbar" aria-label={r.progressLabel} aria-valuemin={0} aria-valuemax={progress.total} aria-valuenow={progress.done}>
            <span style={{ width: `${progress.total ? (progress.done / progress.total) * 100 : 0}%` }} />
          </span>
        </span>
        {active && (
          <span><span className="muted">{r.remaining}</span> {run.remaining_seconds === null ? r.calculating : duration(run.remaining_seconds)}</span>
        )}
        <span className="run-cost">
          <span className="muted">{r.cost}</span> <b>{money(spend.model_usd + spend.judge_usd)}</b>
          {" "}<span className="cap">{`${r.model} ${money(spend.model_usd)}`}</span>
          {" "}<span className="cap">{`${r.judge} ${money(spend.judge_usd)}`}</span>
          {spend.unpriced.length > 0 && <>{" "}<span className="cap">{r.unpriced}</span></>}
        </span>
        {run.gpu && <span className="run-cost">{r.lambda.billing(dollars(run.gpu.cents_per_hour), dollars(run.gpu.spent_cents))}</span>}
        {run.unofficial > 0 && <span className="sig small">{r.unofficial(run.unofficial)}</span>}
        <span className="run-foot-actions">
          <span className="small" aria-live="polite">{confirming && r.cancelConfirm(progress.total - progress.done)}</span>
          {confirming ? (
            <>
              <Button ref={confirm} disabled={busy} onClick={() => act("cancel")}>{r.cancel}</Button>
              <Button variant="primary" onClick={() => ask(false)}>{r.keepRunning}</Button>
            </>
          ) : (
            (active || paused) && (
              <>
                {active || waitingTurn ? <Button disabled={busy} onClick={() => act("pause")}>{r.pause}</Button> : <Button variant="primary" disabled={busy} onClick={() => act("resume")}>{r.resume}</Button>}
                <Button ref={trigger} disabled={busy} onClick={() => ask(true)}>{r.cancel}</Button>
              </>
            )
          )}
        </span>
      </footer>
      {failed && <p className="sig run-msg" role="alert">{failed}</p>}
    </>
  );
}
