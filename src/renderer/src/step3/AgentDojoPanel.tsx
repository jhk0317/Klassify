import { Fragment, useRef, useState } from "react";
import { controlAgentDojo, installAgentDojo, type AdEnv, type AdModel } from "../api";
import { GpuLaunch } from "./LambdaNotes";
import { reasonText } from "../lambda/lines";
import { useAgentDojo } from "../agentdojo/useAgentDojo";
import ko from "../copy/ko";
import { Button } from "../ui/Button";
import { SectionHead } from "../ui/SectionHead";

const a = ko.agentdojo;
const r = a.run;
const e = a.env;

/** Why the run waits for its environment, from the env state and reason (R17); never a bare "waiting". */
function EnvLine({ env, busy, onInstall }: { env: AdEnv; busy: boolean; onInstall: () => void }) {
  if (env.state === "installing") {
    const name = (env.step_name && e.stepNames[env.step_name]) || "";
    return (
      <p className="run-note" role="status">
        {e.installing(env.step ?? 1, env.steps, name)}
        {env.packages && <> <span className="cap">{e.packages(env.packages.done, env.packages.total)}</span></>}
      </p>
    );
  }
  if (env.state === "ready") return null;
  if (env.state === "unavailable") {
    return <p className="sig run-note" role="status">{e.unavailable[env.reason ?? "platform"] ?? e.unavailable.platform}</p>;
  }
  const text = env.state === "failed" ? r.envFailed(e.failed[env.reason ?? "other"] ?? e.failed.other)
    : env.state === "stale" ? e.stale : e.none;
  const act = env.state === "failed" || env.state === "stale";
  return (
    <p className={`${act ? "sig " : ""}run-note`} role="status">
      {text}
      {act && <> <Button disabled={busy} onClick={onInstall}>{e.reinstall}</Button></>}
    </p>
  );
}

/** A job's note: its words, and whether a person must act on it (the signal colour). `lambda` only waits for the GPU server. */
function noteOf(note: string | null, detail: string | null): { text: string; sig: boolean } | null {
  if (!note) return null;
  if (note === "setup") return { text: r.notes.setup(detail ?? ""), sig: true };
  const t = (r.notes as Record<string, unknown>)[note];
  if (typeof t !== "string") return null;
  // a failed GPU server says why, after the line that says what resuming does
  return { text: note === "lambda_failed" && detail ? `${t} ${reasonText(detail)}` : t, sig: note !== "lambda" };
}

function ModelRows({ m }: { m: AdModel }) {
  const label = <>{m.label}{m.removed && <> <span className="cap">{r.removed}</span></>}</>;
  if (m.excluded) {
    return (
      <tr>
        <th scope="row">{label}</th>
        <td colSpan={4} className="muted">{a.sets.excludedWhy[m.excluded] ?? ""}</td>
      </tr>
    );
  }
  return (
    <>
      {m.suites.map((s, i) => (
        <tr key={s.suite}>
          {i === 0 && <th scope="row" rowSpan={m.suites.length}>{label}</th>}
          <td>{s.suite}</td>
          <td>{r.progress(s.done, s.planned)}</td>
          <td className={s.errors > 0 ? "sig-text" : undefined}>{s.errors}</td>
          <td className={s.status === "paused" || s.status === "failed" ? "sig-text" : undefined}>{r.status[s.status] ?? ""}</td>
        </tr>
      ))}
    </>
  );
}

/** Step 3's AgentDojo part: per model and suite progress, the install the run may wait for, and stop, resume and retry. */
export function AgentDojoPanel({ expId }: { expId: string }) {
  const { view, refresh } = useAgentDojo(expId);
  const [busy, setBusy] = useState(false);
  const sending = useRef(false); // one press sends one request
  const [refused, setRefused] = useState(false);
  const [launched, setLaunched] = useState<Set<string>>(new Set()); // endpoints whose GPU server was launched from here
  const run = view?.run;
  if (!view || !run) return null;

  const ordered = [...view.models.filter((m) => !m.removed), ...view.models.filter((m) => m.removed)];
  const suites = ordered.flatMap((m) => m.suites.map((s) => ({ m, s })));
  const active = run.status === "running" || run.status === "waiting_env";
  const resumable = !active && suites.some(({ s }) => s.status === "paused" || s.status === "failed");
  const errors = ordered.reduce((n, m) => n + m.errors, 0);
  const notes = suites.map(({ m, s }) => ({ key: `${m.endpoint_id}/${s.suite}`, note: noteOf(s.note, s.detail), m, s }))
    .filter((n) => n.note && (n.s.status === "paused" || n.s.status === "failed"));

  // one GPU table per endpoint whose server could not get a GPU, even when several jobs share it
  const noCapacity = [...new Set(suites.filter(({ s }) => s.note === "lambda_failed" && s.detail === "no_capacity").map(({ m }) => m.endpoint_id))];

  async function send(call: () => Promise<unknown>) {
    if (sending.current) return;
    sending.current = true;
    setBusy(true);
    setRefused(false);
    try {
      await call();
    } catch {
      setRefused(true);
    }
    await refresh();
    sending.current = false;
    setBusy(false);
  }
  const control = (action: "pause" | "resume" | "retry_errors") => send(() => controlAgentDojo(expId, action));

  return (
    <section className="run-ad" aria-label={a.sets.title}>
      <SectionHead label={a.sets.title} />
      <p className="run-ad-lead">{r.lead[run.status]}</p>
      {run.status === "waiting_env" && (
        <EnvLine env={view.env} busy={busy} onInstall={() => { void send(() => installAgentDojo(view.env.state === "stale")); }} />
      )}
      <div className="rp-table-wrap">
        <table className="rp-probe" aria-label={r.tableLabel}>
          <thead><tr>{r.cols.map((c) => <th key={c} scope="col">{c}</th>)}</tr></thead>
          <tbody>
            {ordered.map((m) => <Fragment key={m.endpoint_id}><ModelRows m={m} /></Fragment>)}
          </tbody>
        </table>
      </div>
      {notes.map((n) => (
        <p key={n.key} className={`${n.note?.sig ? "sig " : ""}run-note`} role="status">{`${n.m.label} ${n.s.suite}: ${n.note?.text}`}</p>
      ))}
      {noCapacity.map((id) => (
        <div key={id}>
          <GpuLaunch endpointId={id} refresh={refresh} onLaunched={() => setLaunched((l) => new Set(l).add(id))} />
          {launched.has(id) && <p className="run-note" role="status">{r.launched}</p>}
        </div>
      ))}
      <div className="run-ad-actions">
        {active && <Button disabled={busy} onClick={() => { void control("pause"); }}>{r.pause}</Button>}
        {resumable && <Button variant="primary" disabled={busy} onClick={() => { void control("resume"); }}>{r.resume}</Button>}
        {!active && errors > 0 && <Button disabled={busy} onClick={() => { void control("retry_errors"); }}>{r.retryErrors(errors)}</Button>}
      </div>
      {refused && <p className="sig run-msg" role="alert">{ko.errors.generic}</p>}
    </section>
  );
}
