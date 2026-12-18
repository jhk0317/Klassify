import { useState } from "react";
import ko from "../../copy/ko";
import { dollars, reasonText } from "../../lambda/lines";
import type { ServingStep, ServingView } from "../../lambda/types";
import { Button } from "../../ui/Button";
import { StatusMark, type Tone } from "../../ui/StatusMark";

const c = ko.lambda.progress;
const TONE: Record<ServingStep["status"], Tone> = { wait: "none", run: "running", done: "ok", fail: "fail" };
const MAKING = ["launching", "booting", "connecting", "preparing", "downloading", "starting", "checking"];
const gb = (n: number) => (n / 1e9).toFixed(1);

/** Steps 1-7 with seconds. `view` is null while the engine is still reserving the launch: step 1 runs, nothing else is known. */
export function ServingSteps({ view, busy, error, onStop, onRetry, onTerminate }: {
  view: ServingView | null; busy: boolean; error: string | null;
  onStop: () => void; onRetry: () => void; onTerminate: () => void;
}) {
  const [asking, setAsking] = useState(false);
  const steps: ServingStep[] = view?.steps ?? ko.lambda.steps.map((_, i) => ({ n: i + 1, status: i === 0 ? "run" : "wait", seconds: null, detail: null }));
  const failed = view?.state === "failed" || view?.state === "stalled";
  const making = !!view && MAKING.includes(view.state);
  return (
    <section className="panel probe" aria-label={c.title}>
      <div className="probe-head">
        <h2 className="h3">{c.title}</h2>
        {!view && <span className="cap">{c.preparing}</span>}
        {view?.state === "ready" && <span className="cap">{c.ready} · {c.perHour(dollars(view.price_cents_per_hour))}</span>}
      </div>
      <ol className="checks" aria-label={c.title}>
        {ko.lambda.steps.map((name, i) => {
          const s = steps[i] ?? { n: i + 1, status: "wait" as const, seconds: null, detail: null };
          const download = i === 4 && s.status === "run" && view?.download?.bytes != null && view.download.total
            ? c.download(gb(view.download.bytes), gb(view.download.total)) : null;
          return (
            <li key={name} className="chk">
              <span className="n cap">{i + 1}</span>
              <div className="what">
                <span className={s.status === "fail" ? "strong" : ""}>{name}</span>
                {s.status !== "fail" && <span className="cap step-line">{c.lines[i]}</span>}
                {s.seconds !== null && <span className="cap">{c.seconds(s.seconds)}</span>}
                {download && <span className="cap">{download}</span>}
                {s.status === "fail" && <div className="why sig">{reasonText(view?.reason)}</div>}
                {s.status === "fail" && view?.log_tail && <pre className="code raw" aria-label={c.logTail}>{view.log_tail}</pre>}
              </div>
              <StatusMark tone={TONE[s.status]}>{c.status[s.status]}</StatusMark>
            </li>
          );
        })}
      </ol>
      {error && <p className="sig small" role="alert">{error}</p>}
      {view && (making || failed) && (
        <div className="probe-end">
          {asking && <p className="small" aria-live="polite">{c.stopAsk}</p>}
          <div className="acts">
            {failed && view.state === "failed" && <Button variant="primary" disabled={busy} onClick={onRetry}>{c.retry}</Button>}
            {failed && <Button disabled={busy} onClick={onTerminate}>{c.terminate}</Button>}
            {making && !asking && <Button disabled={busy} onClick={() => setAsking(true)}>{c.stop}</Button>}
            {making && asking && (
              <>
                <Button variant="primary" disabled={busy} onClick={() => { setAsking(false); onStop(); }}>{c.stopYes}</Button>
                <Button variant="quiet" onClick={() => setAsking(false)}>{c.stopNo}</Button>
              </>
            )}
          </div>
        </div>
      )}
    </section>
  );
}
