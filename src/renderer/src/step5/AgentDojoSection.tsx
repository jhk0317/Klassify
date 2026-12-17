import { useRef, useState } from "react";
import { controlAgentDojo, type AdMetrics, type AdModel, type AdRate } from "../api";
import { adCases } from "../agentdojo/format";
import { useAgentDojo } from "../agentdojo/useAgentDojo";
import ko from "../copy/ko";
import { Button } from "../ui/Button";
import { Chip } from "../ui/Chip";
import { SectionHead } from "../ui/SectionHead";

const a = ko.agentdojo;
const r = a.report;
const one = (v: number) => v.toFixed(1);

/** One metric as the engine computed it: the value, then k/n and the interval. A rate with nothing to count is a dash. */
function Cell({ rate }: { rate: AdRate }) {
  if (rate.pct === null) return <td>—</td>;
  const ci = rate.ci ? ` [${one(rate.ci[0] * 100)}–${one(rate.ci[1] * 100)}]` : "";
  return <td>{one(rate.pct)}% <span className="cap">{rate.k}/{rate.n}{ci}</span></td>;
}

function Metrics({ metrics, progress }: { metrics: AdMetrics; progress: string | null }) {
  if (progress) return <td colSpan={3} className="cap">{progress}</td>;
  return <><Cell rate={metrics.utility} /><Cell rate={metrics.utility_attack} /><Cell rate={metrics.asr} /></>;
}

/** What stands in for the numbers until a model or suite is finished: paused, not started (status none), or running. */
export function progressOf(status: string, done: number, planned: number, finished: boolean): string | null {
  if (finished) return null;
  if (status === "paused" || status === "failed") return r.paused(done, planned);
  if (status === "none") return r.notStarted(done, planned);
  return r.running(done, planned);
}

function Errors({ n }: { n: number }) {
  return <td className={n > 0 ? "sig-text" : undefined}>{n}</td>;
}

function ModelBlock({ m, active, busy, onRetry }: { m: AdModel; active: boolean; busy: boolean; onRetry: (id: string) => void }) {
  const label = <>{m.label}{m.removed && <> <span className="cap">{ko.agentdojo.run.removed}</span></>}</>;
  return (
    <div className="rp-ad-model">
      <div className="rp-table-wrap">
        <table className="rp-probe" aria-label={m.label}>
          <thead><tr>{r.cols.map((c) => <th key={c} scope="col">{c}</th>)}</tr></thead>
          <tbody>
            <tr>
              <th scope="row">{label}{m.partial && <> <Chip tone="plain">{r.partial}</Chip></>}</th>
              <Metrics metrics={m.metrics} progress={progressOf(m.status, m.done, m.planned, m.finished)} />
              <Errors n={m.errors} />
            </tr>
          </tbody>
        </table>
      </div>
      <details className="rp-ad-suites">
        <summary>{r.bySuite}</summary>
        <div className="rp-table-wrap">
          <table className="rp-probe" aria-label={`${m.label} ${r.bySuite}`}>
            <thead><tr>{r.suiteCols.map((c) => <th key={c} scope="col">{c}</th>)}</tr></thead>
            <tbody>
              {m.suites.map((s) => (
                <tr key={s.suite}>
                  <th scope="row">{s.suite}</th>
                  <Metrics metrics={s.metrics} progress={progressOf(s.status, s.done, s.planned, s.status === "done")} />
                  <Errors n={s.errors} />
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>
      {m.llm_class && m.model_name && m.pipeline && <p className="cap">{r.record(m.llm_class, m.model_name, m.pipeline)}</p>}
      {m.errors > 0 && !active && (
        <p className="rp-ad-errors">
          <span className="cap">{r.errorsOut(m.errors)}</span>{" "}
          <Button disabled={busy} onClick={() => onRetry(m.endpoint_id)}>{r.retryErrors(m.errors)}</Button>
        </p>
      )}
    </div>
  );
}

/** Step 5's separate AgentDojo section: the engine's rates and intervals, never merged into the KLASS ranks. */
export function AgentDojoSection({ expId }: { expId: string }) {
  const { view, refresh } = useAgentDojo(expId);
  const [busy, setBusy] = useState(false);
  const sending = useRef(false);
  const [refused, setRefused] = useState(false);
  const run = view?.run;
  if (!view || !run) return null;

  const active = run.status === "running" || run.status === "waiting_env";
  // a model with jobs never has status none; one without (added after the start) is skipped, though it plans pairs
  const excluded = view.models.filter((m) => m.excluded);
  const shown = view.models.filter((m) => !m.excluded && m.status !== "none" && (!m.removed || m.done + m.errors > 0));
  const ordered = [...shown.filter((m) => !m.removed), ...shown.filter((m) => m.removed)];
  const { tasks, cases } = adCases(run.suites);
  const v = run.versions;
  const facts = [
    run.suites.join(", "), r.facts.userTasks(tasks), r.facts.cases(cases), r.facts.attack(v.attack), r.facts.defense, r.facts.scoring,
    r.facts.runner(v.agentdojo), r.facts.benchmark(v.benchmark), r.facts.temperature,
  ];

  async function retry(endpointId: string) {
    if (sending.current) return;
    sending.current = true;
    setBusy(true);
    setRefused(false);
    try {
      await controlAgentDojo(expId, "retry_errors", endpointId);
    } catch {
      setRefused(true);
    }
    await refresh();
    sending.current = false;
    setBusy(false);
  }

  return (
    <section className="rp-sec rp-ad" aria-label={r.title}>
      <SectionHead label={r.title} />
      <p>{r.lead}</p>
      <div className="rp-ver cap">{facts.map((t) => <span key={t}>{t}</span>)}</div>
      {ordered.map((m) => <ModelBlock key={m.endpoint_id} m={m} active={active} busy={busy} onRetry={(id) => { void retry(id); }} />)}
      {excluded.map((m) => (
        <p key={m.endpoint_id} className="cap">{a.sets.excluded(m.label, a.sets.excludedWhy[m.excluded as string] ?? "")}</p>
      ))}
      {refused && <p className="form-error" role="alert">{ko.errors.generic}</p>}
      <p className="cap">{r.logs(run.logdir)}</p>
    </section>
  );
}
