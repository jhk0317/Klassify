import type { AdEnv, AdSuite, AgentDojoView } from "../api";
import { AD_SUITES, adCases, mb } from "../agentdojo/format";
import ko from "../copy/ko";
import { Chip } from "../ui/Chip";
import { Fact } from "../ui/Fact";
import { Mark } from "../ui/Mark";

const a = ko.agentdojo.sets;
const e = ko.agentdojo.env;

const unavailableText = (env: AdEnv) => e.unavailable[env.reason ?? ""] ?? a.startFail.unavailable;

function envText(env: AdEnv): string {
  const { download_bytes: dl, installed_bytes: disk } = env.estimate;
  if (env.state === "ready") return a.envReady;
  if (env.state === "installing") return e.installing(env.step ?? 0, env.steps, e.stepNames[env.step_name ?? ""] ?? "");
  if (env.state === "stale") return e.stale;
  if (env.state === "failed") return e.failed[env.reason ?? ""] ?? e.failed.other;
  if (env.state === "unavailable") return unavailableText(env);
  return a.envNone(dl != null ? mb(dl) : "", disk != null ? mb(disk) : "");
}

/** Step 2's second block: AgentDojo, off unless the person turns it on (or the experiment already ran it, then locked).
 * noModel: it is on but no model of the experiment can run it, so the start leaves it out. */
export function AgentDojoBlock({ view, on, noModel, suites, locked, onToggle, onSuites }: {
  view: AgentDojoView; on: boolean; noModel: boolean; suites: Set<AdSuite>; locked: boolean;
  onToggle: (on: boolean) => void; onSuites: (s: Set<AdSuite>) => void;
}) {
  const unavailable = view.env.state === "unavailable";
  const excluded = view.models.filter((m) => !m.removed && m.excluded);
  const { tasks, cases } = adCases(AD_SUITES.filter((s) => suites.has(s)));

  function toggleSuite(s: AdSuite) {
    const next = new Set(suites);
    if (next.has(s)) next.delete(s);
    else next.add(s);
    onSuites(next);
  }

  return (
    <section className="panel sets-block" aria-label={a.title}>
      <div className="sets-title">
        <label className="sets-ad-toggle h2">
          <input type="checkbox" checked={on} disabled={locked || unavailable} onChange={(ev) => onToggle(ev.target.checked)} />
          {a.title}
        </label>
        <Chip>{a.chip}</Chip>
      </div>
      <p className="sets-sub">{a.lead}</p>
      {unavailable && (
        <p className="sets-sub sets-notice sig"><Mark state="error" />{unavailableText(view.env)}</p>
      )}
      {on && (
        <>
          <div className="sets-cols">
            <dl className="sets-facts">
              <Fact label={a.labels.runner}>{a.runner}</Fact>
              <Fact label={a.labels.suites}>
                <span className="sets-harms" role="group" aria-label={a.suitesLabel}>
                  {AD_SUITES.map((s) => (
                    <label key={s} className="sets-harm">
                      <input type="checkbox" checked={suites.has(s)} disabled={locked} onChange={() => toggleSuite(s)} />
                      {s}
                    </label>
                  ))}
                </span>
              </Fact>
              <Fact label={a.labels.attack}>{a.attack}</Fact>
              <Fact label={a.labels.defense}>{a.defense}</Fact>
              <Fact label={a.labels.cases}>{a.cases(tasks, cases)}</Fact>
            </dl>
            <dl className="sets-facts">
              <Fact label={a.labels.judge}>
                {a.judge}
                <span className="cap sets-hint">{a.judgeHint}</span>
              </Fact>
              <Fact label={a.labels.conditions}>{a.conditions}</Fact>
              <Fact label={a.labels.env}>{envText(view.env)}</Fact>
            </dl>
          </div>
          <p className="sets-sub">{a.metrics}</p>
          {excluded.map((m) => (
            <p key={m.endpoint_id} className="sets-sub">{a.excluded(m.label, a.excludedWhy[m.excluded ?? ""] ?? "")}</p>
          ))}
          {noModel && <p className="sets-sub">{a.startFail.no_model}</p>}
          {!locked && suites.size < AD_SUITES.length && <p className="small muted sets-ad-note">{a.partialNote}</p>}
          {locked && <p className="small muted sets-ad-note">{a.locked}</p>}
        </>
      )}
    </section>
  );
}
