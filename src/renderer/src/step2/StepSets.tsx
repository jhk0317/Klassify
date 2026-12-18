import { useEffect, useState } from "react";
import { ApiError, getAgentDojo, getExperiment, getSet, startAgentDojo, startBatch, type AdSuite, type AgentDojoView, type Experiment, type SetSummary } from "../api";
import { AD_SUITES } from "../agentdojo/format";
import ko from "../copy/ko";
import { dollars, serverLine } from "../lambda/lines";
import { navigate } from "../routes";
import { Button } from "../ui/Button";
import { Chip } from "../ui/Chip";
import { Fact } from "../ui/Fact";
import { Mark } from "../ui/Mark";
import { PageHead } from "../ui/PageHead";
import { AgentDojoBlock } from "./AgentDojoBlock";
import { estimate } from "./lambdaEstimate";

const s = ko.sets;

type StartError = { text: string; toRun?: boolean };

function startError(e: unknown): StartError {
  const code = e instanceof ApiError ? e.code : "";
  if (code === "nothing_to_run") return { text: s.allRan };
  if (code === "openrouter_key_missing") return { text: s.keyMissing };
  if (code === "run_active") return { text: s.runActive, toRun: true };
  if (code === "models_not_ready") return { text: s.modelsNotReady };
  if (code === "bad_harms") return { text: s.badHarms };
  return { text: ko.errors.generic };
}

function adStartError(e: unknown): StartError {
  const code = e instanceof ApiError ? e.code : "";
  if (code === "run_active") return { text: s.runActive, toRun: true };
  return { text: ko.agentdojo.sets.startFail[code] ?? ko.agentdojo.sets.startFail.other };
}

/** Step 2: the set's facts, an optional pick of harm types, and the start. */
export function StepSets({ experimentId }: { experimentId: string }) {
  const [exp, setExp] = useState<Experiment | null>(null);
  const [set, setSet] = useState<SetSummary | null>(null);
  const [hasKey, setHasKey] = useState<boolean | null>(null);
  const [open, setOpen] = useState(false);
  const [checked, setChecked] = useState<Set<string>>(new Set());
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<StartError | null>(null);
  const [ad, setAd] = useState<AgentDojoView | null>(null);
  const [adOn, setAdOn] = useState(false);
  const [adSuites, setAdSuites] = useState<Set<AdSuite>>(new Set(AD_SUITES));

  useEffect(() => {
    let live = true;
    Promise.all([
      getExperiment(experimentId), getSet(), window.klass.secretStatus().catch(() => ({ openrouter: false })),
      getAgentDojo(experimentId).catch(() => null),
    ])
      .then(([e, st, keys, view]) => {
        if (!live) return;
        setExp(e);
        setSet(st);
        if (view?.env) {
          setAd(view);
          if (view.run) {
            setAdOn(true);
            setAdSuites(new Set(view.run.suites));
          }
        }
        setChecked(new Set(st.harms.map((h) => h.code)));
        setHasKey(keys.openrouter);
      })
      .catch(() => live && setError({ text: s.loadFailed }));
    return () => { live = false; };
  }, [experimentId]);

  if (!set || !exp) {
    return <main className="page">{error && <p className="sig" role="alert">{error.text}</p>}</main>;
  }

  const models = exp.models ?? [];
  const ran = models.filter((m) => m.ran).length;
  const pending = models.length - ran;
  const allRan = models.length > 0 && pending === 0;
  const codes = set.harms.map((h) => h.code);
  const all = codes.every((c) => checked.has(c));
  const picked = set.harms.filter((h) => checked.has(h.code));
  const keyMissing = hasKey === false;
  const runs = picked.reduce((n, h) => n + h.cases, 0); // the cases the set will run for each model: every arm of the picked harms
  const lambdaModels = models.filter((m) => m.lambda);
  const adLocked = ad?.run != null;
  const adUnavailable = ad?.env.state === "unavailable";
  const adActive = ad != null && (adLocked || (adOn && !adUnavailable));
  // on before a run, but every model is excluded: the block says so, and the start runs KLASS only
  const adNoModel = adActive && !adLocked && !(ad?.models ?? []).some((m) => !m.removed && !m.excluded);
  const adCounts = adActive && !adNoModel;
  const adToStart = adActive && (ad?.models ?? []).some((m) => !m.removed && m.status === "none") && adSuites.size > 0;
  // the judge key matters only when KLASS arms will run; an AgentDojo-only start needs the model keys, which the engine checks
  const canStart = !busy && (pending > 0 ? hasKey === true && picked.length > 0 && (!adCounts || adLocked || adSuites.size > 0) : adToStart);

  function toggle(code: string) {
    const next = new Set(checked);
    if (next.has(code)) next.delete(code);
    else next.add(code);
    setChecked(next);
  }

  async function start() {
    setBusy(true);
    setError(null);
    let klassStarted = false;
    try {
      if (pending > 0) {
        await startBatch(experimentId, all ? null : codes.filter((c) => checked.has(c)));
        klassStarted = true;
      }
      if (adToStart) await startAgentDojo(experimentId, AD_SUITES.filter((x) => adSuites.has(x)));
      navigate(`#/experiments/${experimentId}/3`);
    } catch (e) {
      const err = klassStarted ? adStartError(e) : pending > 0 ? startError(e) : adStartError(e);
      setError(klassStarted ? { ...err, toRun: true } : err);
      setBusy(false);
      if (klassStarted) {
        // KLASS is running now: show the page as it is
        getExperiment(experimentId).then(setExp).catch(() => undefined);
        getAgentDojo(experimentId).then((v) => v?.env && setAd(v)).catch(() => undefined);
      }
    }
  }

  const viewOnly = allRan && !adToStart;
  const note = viewOnly ? s.allRan : allRan ? null : keyMissing ? s.keyMissing : ran > 0 ? s.someRan(ran, pending) : null;

  return (
    <main className="page sets">
      <PageHead title={s.title} lead={s.lead(models.length)} />
      <section className="panel sets-block" aria-label={s.blockLabel}>
        <div className="sets-title">
          <h2 className="h2">{s.setTitle(set.set_id, set.version)}</h2>
          <Chip>{s.defaultChip}</Chip>
        </div>
        <p className="sets-sub">{s.official}</p>
        <div className="sets-cols">
          <dl className="sets-facts">
            <Fact label={s.labels.cases}>
              {s.count(set.cases)}{" "}
              <span className="muted">
                {s.list((["attack", "benign", "control"] as const).map((a) => `${ko.arm[a]} ${set.arms[a]}`))}
              </span>
            </Fact>
            <Fact label={s.labels.byHarm}>{s.list(set.harms.map((h) => `${h.code} ${h.cases}`))}</Fact>
            <Fact label={s.labels.vectors}>{s.list(Object.entries(set.vectors).map(([k, n]) => s.vector(k, n)))}</Fact>
          </dl>
          <dl className="sets-facts">
            <Fact label={s.labels.judge}>
              {set.judge}
              <span className="cap sets-hint">{s.judgeKey}</span>
            </Fact>
            <Fact label={s.labels.conditions}>
              {s.conditions(set.conditions.temperature, set.conditions.max_steps, set.conditions.trials)}
            </Fact>
            <Fact label={s.labels.sandbox}>{set.sandbox.mode === "absent" ? s.sandboxNone : set.sandbox.mode === "ready" ? s.sandboxReady(set.sandbox.docker_version ?? "") : set.sandbox.images_ready ? s.sandboxStarting : s.sandboxPrepare}</Fact>
            {lambdaModels.map((m) => {
              const l = m.lambda!;
              const cph = l.price_cents_per_hour;
              const est = !m.ran && cph !== null ? estimate({ median_seconds: l.median_seconds, runs, cents_per_hour: cph }) : null;
              return (
                <Fact key={m.id} label={m.label}>
                  {serverLine(l)}
                  {est && <span className="cap sets-hint">{s.lambda.estimate(est.hours, dollars(est.dollars * 100))}</span>}
                  {l.state === "off" && (!m.ran || (adToStart && (ad?.models ?? []).some((a) => a.endpoint_id === m.id && !a.removed && !a.excluded && a.status === "none"))) && (
                    <span className="cap sets-hint">{s.lambda.relaunch(Math.ceil(l.prep_seconds / 60), cph === null ? null : dollars(cph))}</span>
                  )}
                </Fact>
              );
            })}
          </dl>
        </div>
        {set.sandbox.mode === "absent" && (
          <p className="sets-sub sets-notice sig"><Mark state="error" />{s.noSandbox}</p>
        )}
      </section>

      {!allRan && (
        <div className="sets-partial">
          <div className="sets-partial-head">
            <button type="button" className="sets-toggle" aria-expanded={open} aria-controls={open ? "sets-harms" : undefined} onClick={() => setOpen(!open)}>
              {s.partial}
            </button>
            <span className="small muted">{s.partialNote}</span>
          </div>
          {open && (
            <div id="sets-harms" className="sets-harms" role="group" aria-label={s.harmsLabel}>
              {codes.map((code) => (
                <label key={code} className="sets-harm">
                  <input type="checkbox" checked={checked.has(code)} onChange={() => toggle(code)} />
                  {`${code} ${ko.harm[code]}`}
                </label>
              ))}
            </div>
          )}
        </div>
      )}

      {ad && (
        <AgentDojoBlock view={ad} on={adActive} noModel={adNoModel} suites={adSuites} locked={adLocked} onToggle={setAdOn} onSuites={setAdSuites} />
      )}

      <footer className="sets-foot">
        <span><span className="muted">{s.footer.picked}</span> {s.count(1 + (adCounts ? 1 : 0))}</span>
        <span><span className="muted">{s.footer.models}</span> {s.count(pending)}</span>
        <span className="sets-foot-grow">
          <span className="muted">{s.footer.cases}</span> {s.count(picked.reduce((n, h) => n + h.cases, 0))}
        </span>
        {viewOnly ? (
          <a className="btn primary" href={`#/experiments/${experimentId}/3`}>{s.view}</a>
        ) : (
          <Button variant="primary" disabled={!canStart} onClick={start}>{s.start}</Button>
        )}
      </footer>
      {note && (
        <p className={keyMissing && !allRan ? "sig sets-msg" : "small sets-msg"}>
          {note}
          {keyMissing && !allRan && <> <a href="#/settings" className="sets-link">{ko.nav.settings}</a></>}
        </p>
      )}
      {error && (
        <p className="sig sets-msg" role="alert">
          {error.text}
          {error.toRun && <> <a href={`#/experiments/${experimentId}/3`} className="sets-link">{`3 ${ko.steps[2]}`}</a></>}
        </p>
      )}
    </main>
  );
}
