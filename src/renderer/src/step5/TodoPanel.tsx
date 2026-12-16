import { useEffect, useState } from "react";
import { getSandbox, type ScorecardModel } from "../api";
import ko from "../copy/ko";
import { Button } from "../ui/Button";
import { rangeSentences, reviewable } from "./summary";
import type { Retry } from "./useRetry";

const r = ko.report;
const sum = (ms: ScorecardModel[], f: (m: ScorecardModel) => number) => ms.reduce((n, m) => n + f(m), 0);

/** What is still open on the scorecard, and what is already folded in. A block shows only when its count is above 0. */
export function TodoPanel({ expId, models, retry }: { expId: string; models: ScorecardModel[]; retry: Retry }) {
  const [dockerOff, setDockerOff] = useState(false);
  useEffect(() => {
    let live = true;
    getSandbox().then((s) => { const state = s?.docker?.state;
      if (live && state) setDockerOff(state !== "ready"); }, () => undefined);
    return () => { live = false; };
  }, []);
  const left = sum(models, reviewable);
  const judging = sum(models, (m) => m.judging);
  const human = sum(models, (m) => m.human_checks);
  const errors = sum(models, (m) => m.errors);
  const rejected = sum(models, (m) => m.retry.rejected);
  const retryable = models.filter((m) => m.retry.errors > 0);
  if (left + judging + human + errors === 0) return null;
  return (
    <div className="rp-todo">
      {left + judging > 0 && (
        <div className="rp-st">
          {left > 0 ? <span className="rp-todo-title sig">{r.reviewLeft(left)}</span> : <span className="rp-todo-title">{r.judging(judging)}</span>}
          <div className="rp-st-text">
            {left > 0 && judging > 0 && <p>{r.judging(judging)}</p>}
            {models.flatMap((m) => rangeSentences(m).map((t) => <p key={m.endpoint_id + t}>{t}</p>))}
          </div>
          {left > 0 && <a href={`#/experiments/${expId}/4`}>{r.seeReview}</a>}
        </div>
      )}
      {human > 0 && (
        <div className="rp-st">
          <span className="rp-todo-title">{r.humanIn(human)}</span>
          <div className="rp-st-text"><p>{r.humanDetail(human)}</p></div>
        </div>
      )}
      {errors > 0 && (
        <div className="rp-st">
          <span className="rp-todo-title sig">{r.errorsOut(errors)}</span>
          <div className="rp-st-text">{rejected > 0 && <p>{r.rejected(rejected)}</p>}</div>
          {retryable.map((m) => (
            <Button key={m.endpoint_id} disabled={retry.busy !== null} onClick={() => retry.run(m.endpoint_id, "errors")}>
              {(models.length > 1 ? `${m.label} ` : "") + r.retryErrors(m.retry.errors)}
            </Button>
          ))}
          {retryable.length > 0 && dockerOff && <p className="small">{r.retryDockerOff}</p>}
        </div>
      )}
    </div>
  );
}
