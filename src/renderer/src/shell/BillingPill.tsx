import { useState } from "react";
import { lambdaServingKeep } from "../api";
import ko from "../copy/ko";
import { dollars, minutesUntil } from "../lambda/lines";
import { useLambdaStatus } from "../lambda/LambdaStatus";

const p = ko.lambda.pill;

/** The GPU bill in a header while an instance bills; a click opens Settings at the Lambda section. */
export function BillingPill() {
  const status = useLambdaStatus();
  const [keepFailed, setKeepFailed] = useState(false);
  const b = status?.billing;
  if (!status || !b) return null;
  const perHour = dollars(b.cents_per_hour);
  const gpu = b.gpu ? `GPU ${b.gpu}` : "GPU";
  const billable = status.servings.filter((s) => s.billable);
  const booting = b.count === 1 && billable.length === 1 && billable[0].first_healthy === null;
  const text = booting
    ? p.booting(gpu, perHour)
    : b.count > 1 ? p.many(b.count, perHour, dollars(b.spent_cents)) : p.one(gpu, perHour, dollars(b.spent_cents));
  const keepable = billable.filter((s) => s.idle_ends_at);
  const keep = () => {
    Promise.all(keepable.map((s) => lambdaServingKeep(s.id).then(() => true, () => false)))
      .then((oks) => setKeepFailed(oks.some((ok) => !ok)));
  };

  return (
    <span className="hd-bill sig">
      <a className="hd-bill-link" href="#/settings/lambda" title={p.tax}>{text}</a>
      {b.idle_ends_at && <span className="hd-bill-note">{p.endsIn(minutesUntil(b.idle_ends_at, Date.now()))}</span>}
      {b.kept_for_paused && <span className="hd-bill-note">{p.pausedKept}</span>}
      {b.unknown && <span className="hd-bill-note">{p.whys[status.lambda] ? p.unknownWhy(p.whys[status.lambda]) : p.unknown}</span>}
      {b.idle_ends_at && keepable.length > 0 && <button type="button" className="hd-bill-keep" onClick={keep}>{p.keepOn}</button>}
      {keepFailed && <span className="hd-bill-note sig">{p.keepFailed}</span>}
    </span>
  );
}
