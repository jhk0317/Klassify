import type { Check, Probe, ProbeResult } from "../api";
import ko from "../copy/ko";
import { Button } from "../ui/Button";
import { Chip } from "../ui/Chip";
import { StatusMark } from "../ui/StatusMark";
import { CHECK_TITLES, consequence, probeText, warningText } from "./probeText";

const c = ko.connect.probe;

export function ProbePanel({ probe, added, onRetry, onAccept }: { probe: Probe; added: boolean; onRetry: () => void; onAccept: () => void }) {
  const running = probe.status === "running";
  const result = (probe.result ?? {}) as Partial<ProbeResult> & { error?: string };
  const checks: Check[] = result.checks ?? [];
  const byN = new Map(checks.map((k) => [k.n, k]));
  const firstFail = checks.find((k) => k.status === "fail");
  const passedAll = probe.status === "done" && result.ok === true;

  return (
    <section className="panel probe" aria-label={c.title}>
      <div className="probe-head">
        <h2 className="h3">{c.title}</h2>
        <Chip>{c.version}</Chip>
      </div>
      {probe.status === "error" && (
        <p className="sig small">{probeText("connection", result.error ?? "error", result.error ?? null)}</p>
      )}
      {probe.status === "interrupted" && <p className="muted small">{c.interrupted}</p>}
      <ol className="checks">
        {CHECK_TITLES.map((title, i) => {
          const k = byN.get(i + 1);
          return (
            <li key={title} className="chk">
              <span className="n cap">{i + 1}</span>
              <div className="what">
                <span className={k?.status === "fail" ? "strong" : ""}>{title}</span>
                {k && k.attempts > 1 && <span className="cap">{c.attempts(k.attempts)}</span>}
                {k?.status === "fail" && k.code && <div className="why">{probeText(k.kind, k.code, k.detail)}</div>}
                {k?.status === "fail" && k.raw && <pre className="code raw">{k.raw}</pre>}
              </div>
              {k ? (
                <StatusMark tone={k.status === "pass" ? "ok" : k.status === "fail" ? "fail" : "none"}>{c.status[k.status]}</StatusMark>
              ) : running ? (
                <StatusMark tone="running">{c.running}</StatusMark>
              ) : (
                <span />
              )}
            </li>
          );
        })}
      </ol>
      {(result.warnings ?? []).length > 0 && (
        <div className="probe-warn">
          <span className="small strong">{c.warnings}</span>
          {(result.warnings ?? []).map((w) => <p key={w.code} className="cap">{warningText(w)}</p>)}
        </div>
      )}
      {passedAll && added && <p className="probe-added">{c.added}</p>}
      {!running && !passedAll && (
        <div className="probe-end">
          {firstFail && <p className="probe-conseq">{consequence(firstFail.kind)}</p>}
          <div className="acts">
            <Button variant="primary" onClick={onRetry}>{c.retry}</Button>
            {probe.status === "done" && firstFail && <Button onClick={onAccept}>{c.accept}</Button>}
          </div>
        </div>
      )}
    </section>
  );
}
