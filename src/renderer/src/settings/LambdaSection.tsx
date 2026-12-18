import { useEffect, useRef, useState } from "react";
import { lambdaServingStop, lambdaSettings } from "../api";
import ko from "../copy/ko";
import { codeOf, dollars, reasonText, stateWord, terminateOrphan } from "../lambda/lines";
import { useLambdaStatus } from "../lambda/LambdaStatus";
import type { LambdaSettings, LambdaSettingsPatch } from "../lambda/types";
import { Button } from "../ui/Button";
import { Segmented } from "../ui/Segmented";
import { SectionHead } from "../ui/SectionHead";
import { SettingRow } from "../ui/SettingRow";

const c = ko.lambda.settings;
const IDLE: Array<LambdaSettings["idle_minutes"]> = [10, 20, 60, null];
const HOURS: Array<LambdaSettings["watchdog_hours"]> = [6, 12, 24, 48, null];
const ANCHOR = "#/settings/lambda";

/** The values of a Segmented are strings; null is "null", a flag "true" or "false". */
const key = (v: number | string | boolean | null) => String(v);

/** Settings' Lambda section: the instances that bill, and the idle, quit and watchdog choices. */
export function LambdaSection() {
  const status = useLambdaStatus();
  const [saved, setSaved] = useState<LambdaSettings | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [stopError, setStopError] = useState<string | null>(null);
  const [gone, setGone] = useState<Set<string>>(new Set());
  const section = useRef<HTMLElement>(null);

  // The pill links to #/settings/lambda: bring this section into view.
  useEffect(() => {
    const show = () => { if (window.location.hash === ANCHOR) section.current?.scrollIntoView?.({ block: "start" }); };
    show();
    window.addEventListener("hashchange", show);
    return () => window.removeEventListener("hashchange", show);
  }, []);
  // The next poll carries what was saved.
  useEffect(() => setSaved(null), [status?.settings]);

  if (!status) return null;
  const settings = saved ?? status.settings;
  const rows = status.servings.filter((s) => s.billable);
  const orphans = status.notices.filter((x) => x.kind === "orphan" && x.instance_id && !gone.has(x.id));
  const now = Date.now();

  async function save(patch: LambdaSettingsPatch) {
    try {
      setSaved(await lambdaSettings(patch));
      setError(null);
    } catch (e) {
      setError(ko.lambda.reasons[codeOf(e)] ?? c.saveFailed);
    }
  }
  async function stop(act: () => Promise<unknown>) {
    try {
      await act();
      setStopError(null);
    } catch (e) {
      setStopError(reasonText(codeOf(e)));
    }
  }
  const choice = <T extends number | string | boolean | null>(values: T[], label: (v: T) => string, current: T, field: keyof LambdaSettings, name: string) => (
    <Segmented label={name} value={key(current)} options={values.map((v) => ({ value: key(v), label: label(v) }))}
      onChange={(k) => save({ [field]: values.find((v) => key(v) === k) } as LambdaSettingsPatch)} />
  );

  return (
    <section id="lambda-section" ref={section}>
      <SectionHead label={c.section} />
      <p className="sec-caption">{c.caption}</p>

      <SettingRow name={c.instances} hint={c.instancesHint} />
      {rows.length + orphans.length === 0 ? (
        <p className="lam-inst-empty">{c.noInstances}</p>
      ) : (
        <ul className="lam-inst" aria-label={c.instances}>
          {rows.map((s) => (
            <li key={s.id}>
              <span className="lam-type">{s.gpu ?? s.instance_type}</span>
              <span className="lam-cell">{s.region}</span>
              <span className="lam-cell">{stateWord(s, now)}</span>
              <span className="lam-cell">{c.perHour(dollars(s.price_cents_per_hour))}</span>
              <span className="lam-cell">{c.spent(dollars(s.spent_cents))}</span>
              <Button onClick={() => stop(() => lambdaServingStop(s.id))}>{c.terminate}</Button>
            </li>
          ))}
          {orphans.map((x) => (
            <li key={x.id}>
              <span className="lam-type">{x.gpu ?? x.instance_type}</span>
              <span className="lam-cell">{c.orphanState}</span>
              {x.price_cents_per_hour !== null && <span className="lam-cell">{c.perHour(dollars(x.price_cents_per_hour))}</span>}
              <span className="lam-cell">{c.noSpent}</span>
              <Button onClick={() => stop(async () => { await terminateOrphan(x); setGone((g) => new Set(g).add(x.id)); })}>{c.terminate}</Button>
            </li>
          ))}
        </ul>
      )}
      {stopError && <p className="form-error">{stopError}</p>}

      <SettingRow name={c.idle} hint={c.idleHint}>
        {choice(IDLE, (v) => (v === null ? c.keepOn : `${v}분`), settings.idle_minutes, "idle_minutes", c.idle)}
      </SettingRow>
      <SettingRow name={c.quit} hint={c.quitHint}>
        {choice(["keep", "terminate"] as const, (v) => (v === "keep" ? c.keepOn : c.terminateOption), settings.quit_with_runs, "quit_with_runs", c.quit)}
      </SettingRow>
      <SettingRow name={c.watchdog} hint={c.watchdogNote}>
        {choice([true, false], (v) => (v ? c.watchdogOn : c.watchdogOff), settings.watchdog, "watchdog", c.watchdog)}
      </SettingRow>
      {settings.watchdog ? (
        <SettingRow name={c.limit} hint={c.limitHint}>
          {choice(HOURS, (v) => (v === null ? c.noLimit : c.hours(v)), settings.watchdog_hours, "watchdog_hours", c.limit)}
        </SettingRow>
      ) : (
        <p className="sec-caption">{c.watchdogOffLine}</p>
      )}
      {status.ssh_fingerprint && (
        <SettingRow name={c.fingerprint} hint={c.fingerprintHint}>
          <span className="code">{status.ssh_fingerprint}</span>
        </SettingRow>
      )}
      {error && <p className="form-error">{error}</p>}
    </section>
  );
}
