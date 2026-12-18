import { useState } from "react";
import { ApiError, lambdaInstanceTerminate, lambdaNoticeDismiss, lambdaServingStop } from "../api";
import ko from "../copy/ko";
import { codeOf, dollars, hoursMinutes, reasonText } from "../lambda/lines";
import { useLambdaStatus } from "../lambda/LambdaStatus";
import type { LambdaNotice } from "../lambda/types";
import { Button } from "../ui/Button";

const n = ko.lambda.notices;

function line(x: LambdaNotice): string | null {
  switch (x.kind) {
    case "kept_while_closed":
      if (x.minutes_closed === null || x.spent_closed_cents === null || x.spent_total_cents === null) return n.keptUnknown;
      return n.kept(hoursMinutes(x.minutes_closed), dollars(x.spent_closed_cents), dollars(x.spent_total_cents));
    case "watchdog_ended": return n.watchdog(x.hours_limit ?? 0);
    case "orphan": return n.orphan(x.gpu ?? x.instance_type ?? "", x.price_cents_per_hour === null ? null : dollars(x.price_cents_per_hour));
    case "terminated_pending": return n.pending;
    default: return null;
  }
}

/** What happened to a Lambda instance while the app was closed, above the experiment list. */
export function LambdaNotices() {
  const status = useLambdaStatus();
  // What this view has already dealt with, until the next poll stops returning it.
  const [gone, setGone] = useState<Set<string>>(new Set());
  const [stopped, setStopped] = useState<Set<string>>(new Set());
  const [failed, setFailed] = useState<Record<string, string>>({});
  const add = (set: Set<string>, id: string) => new Set(set).add(id);

  const items = (status?.notices ?? []).filter((x) => !gone.has(x.id) && line(x) !== null);
  if (!status || items.length === 0) return null;

  const run = async (id: string, act: () => Promise<unknown>, done: () => void) => {
    try {
      await act();
      done();
    } catch (e) {
      setFailed((f) => ({ ...f, [id]: reasonText(codeOf(e)) }));
    }
  };
  const dismiss = (x: LambdaNotice) =>
    lambdaNoticeDismiss(x.id).catch((e) => { if (!(e instanceof ApiError && e.code === "notice_not_found")) throw e; }).then(() => undefined);

  return (
    <div className="lam-notices" role="region" aria-label={n.list}>
      {items.map((x) => {
        const live = x.serving_id !== null && !stopped.has(x.id) && status.servings.some((s) => s.id === x.serving_id && s.billable);
        const stop =
          x.kind === "kept_while_closed" && live
            ? () => run(x.id, () => lambdaServingStop(x.serving_id as string), () => setStopped((s) => add(s, x.id)))
            : x.kind === "orphan" && x.instance_id
              ? () => run(x.id, () => lambdaInstanceTerminate(x.instance_id as string), () => setGone((s) => add(s, x.id)))
              : null;
        return (
          <div key={x.id} className="lam-notice">
            <span className="lam-notice-text">{line(x)}{failed[x.id] && <span className="form-error"> {failed[x.id]}</span>}</span>
            <span className="lam-notice-actions">
              {stop && <Button onClick={stop}>{n.terminate}</Button>}
              {x.kind !== "orphan" && <Button variant="quiet" onClick={() => run(x.id, () => dismiss(x), () => setGone((s) => add(s, x.id)))}>{n.dismiss}</Button>}
            </span>
          </div>
        );
      })}
    </div>
  );
}
