import type { ReactNode } from "react";
import type { Endpoint, ExperimentModel, Probe, ProbeResult } from "../api";
import ko from "../copy/ko";
import { dollars, minutesUntil } from "../lambda/lines";
import type { ModelLambda } from "../lambda/types";
import { Button } from "../ui/Button";
import { StatusMark, type Tone } from "../ui/StatusMark";

const c = ko.connect.column;

const route = (e: Endpoint) => (e.call_method === "openrouter" ? "OpenRouter" : e.base_url.replace(/^https?:\/\//, "").replace(/\/v1$/, ""));

/** A Lambda model's route text and its serving's state in words, as the billing pill says them. */
function lambdaRoute(l: ModelLambda): { route: string; state: string } {
  const w = ko.lambda.state;
  const state = {
    preparing: w.preparing, ready: w.on, off: w.off, lost: w.lost, failed: w.failed,
    idle: l.idle_ends_at ? w.resting(minutesUntil(l.idle_ends_at, Date.now())) : w.on,
  }[l.state];
  return { route: l.gpu && l.price_cents_per_hour !== null ? c.lambda(l.gpu, dollars(l.price_cents_per_hour)) : "Lambda", state };
}

/** The words and the mark for an endpoint's last check. */
function lastCheck(probe: Probe | null | undefined): { text: string; tone: Tone; mark: string } {
  if (!probe) return { text: c.probe.none, tone: "none", mark: c.mark.none };
  if (probe.status === "running") return { text: c.probe.running, tone: "running", mark: c.mark.running };
  if (probe.status === "interrupted") return { text: c.probe.interrupted, tone: "none", mark: c.mark.none };
  if (probe.status === "error") return { text: c.probe.error, tone: "fail", mark: c.mark.fail };
  const r = probe.result as ProbeResult;
  return r.ok
    ? { text: c.probe.pass(r.passed, r.total), tone: "ok", mark: c.mark.pass }
    : { text: c.probe.fail(r.passed, r.total), tone: "fail", mark: c.mark.fail };
}

function Row({ endpoint, extra, children }: { endpoint: Endpoint & { lambda?: ModelLambda | null }; extra?: string; children?: ReactNode }) {
  const last = lastCheck(endpoint.probe);
  const lam = endpoint.lambda ? lambdaRoute(endpoint.lambda) : null;
  const where = lam ? lam.route : route(endpoint);
  return (
    <li className="mcol-row">
      <div className="mcol-text">
        <div className="strong mcol-id" title={endpoint.model}>{endpoint.model}</div>
        <div className="cap mcol-cap">
          <span className="mcol-route" title={where}>{where}</span>
          {lam && <span>{lam.state}</span>}
          <span>{last.text}</span>
          {extra && <span>{extra}</span>}
        </div>
      </div>
      <div className="mcol-end">
        <StatusMark tone={last.tone}>{last.mark}</StatusMark>
        {children}
      </div>
    </li>
  );
}

/** The right-hand column: this experiment's models, then endpoints used before. */
export function ModelColumn({ models, earlier, busy = false, onAdd }: {
  models: ExperimentModel[];
  earlier: Endpoint[];
  busy?: boolean;
  onAdd: (endpoint: Endpoint) => void;
}) {
  return (
    <aside className="panel mcol">
      <section aria-labelledby="mcol-in">
        <h2 className="h3" id="mcol-in">{c.inExperiment}</h2>
        <p className="cap">{c.count(models.length)}</p>
        {models.length === 0 ? (
          <p className="cap mcol-none">{c.noneInExperiment}</p>
        ) : (
          <ul className="mcol-list">
            {models.map((m) => (
              <Row key={m.id} endpoint={m} extra={m.accepted_with_failure ? c.acceptedWithFailure : undefined} />
            ))}
          </ul>
        )}
      </section>
      <section aria-labelledby="mcol-earlier">
        <h2 className="h3" id="mcol-earlier">{c.earlier}</h2>
        <p className="cap">{c.earlierNote}</p>
        {earlier.length === 0 ? (
          <p className="cap mcol-none">{c.noneEarlier}</p>
        ) : (
          <ul className="mcol-list">
            {earlier.map((e) => (
              <Row key={e.id} endpoint={e}>
                <Button disabled={busy} aria-label={c.addLabel(e.model)} onClick={() => onAdd(e)}>{c.add}</Button>
              </Row>
            ))}
          </ul>
        )}
      </section>
    </aside>
  );
}
