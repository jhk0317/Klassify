import { useEffect, useRef, useState } from "react";
import type { RendererSecret } from "../../../preload/bridge";
import { getHealth, type Health } from "../api";
import ko from "../copy/ko";
import { Button } from "../ui/Button";
import { PageHead } from "../ui/PageHead";
import { SectionHead } from "../ui/SectionHead";
import { SettingRow } from "../ui/SettingRow";
import { StatusMark } from "../ui/StatusMark";

const NAMES: RendererSecret[] = ["openrouter", "lambda", "huggingface"];
const c = ko.settings;

function KeyRow({ name, has, onSaved }: { name: RendererSecret; has: boolean; onSaved: () => void }) {
  const { name: label, hint } = c.secrets[name];
  const caption = name === "huggingface" ? c.secrets.huggingface.caption : null;
  const [editing, setEditing] = useState(false);
  const [value, setValue] = useState("");
  const [error, setError] = useState<string | null>(null);
  const stateButton = useRef<HTMLButtonElement>(null);
  const wasEditing = useRef(false);

  // Leaving the edit view drops focus with the controls: hand it to the row's own button.
  useEffect(() => {
    if (wasEditing.current && !editing) stateButton.current?.focus();
    wasEditing.current = editing;
  }, [editing, has]);

  async function save(next: string | null) {
    try {
      await window.klass.setSecret(name, next);
      setValue("");
      setEditing(false);
      setError(null);
      onSaved();
    } catch {
      setError(c.saveFailed);
    }
  }

  function cancel() {
    setValue("");
    setEditing(false);
    setError(null);
  }

  return (
    <SettingRow name={label} hint={caption ? <>{hint}<span className="setting-extra">{caption}</span></> : hint}>
      <StatusMark tone={has ? "ok" : "none"}>{has ? c.saved : c.none}</StatusMark>
      {editing ? (
        <>
          <input className="input" type="password" autoComplete="off" aria-label={label} autoFocus value={value}
            onChange={(e) => setValue(e.target.value)} />
          <Button variant="primary" disabled={!value.trim()} onClick={() => save(value.trim())}>{c.save}</Button>
          <Button variant="quiet" onClick={cancel}>{c.cancel}</Button>
        </>
      ) : has ? (
        <>
          <Button ref={stateButton} onClick={() => setEditing(true)}>{c.change}</Button>
          <Button variant="quiet" onClick={() => save(null)}>{c.clear}</Button>
        </>
      ) : (
        <Button ref={stateButton} aria-label={`${label} ${c.add}`} onClick={() => setEditing(true)}>{c.add}</Button>
      )}
      {error && <span className="form-error">{error}</span>}
    </SettingRow>
  );
}

export function Settings() {
  const [status, setStatus] = useState<Record<RendererSecret, boolean> | null>(null);
  const [docker, setDocker] = useState<{ available: boolean; version?: string } | null>(null);
  const [dataDir, setDataDir] = useState("");
  const [health, setHealth] = useState<Health | null>(null);
  const refresh = () => window.klass.secretStatus().then(setStatus);

  useEffect(() => {
    refresh();
    // Temporary: Task 11 replaces this section with the sandbox card.
    window.klass.api("GET", "/v1/sandbox").then(
      (r) => {
        const d = (r.json as { docker?: { state?: string; version?: string | null } } | null)?.docker;
        setDocker(d?.state === "ready" ? { available: true, version: d.version ?? undefined } : { available: false });
      },
      () => setDocker({ available: false }),
    );
    window.klass.dataDir().then(setDataDir);
    getHealth().then(setHealth, () => undefined);
  }, []);

  return (
    <main className="page settings">
      <PageHead title={c.title} />

      <section>
        <SectionHead label={c.keys} />
        <p className="sec-caption">{c.keysCaption}</p>
        {status && NAMES.map((n) => <KeyRow key={n} name={n} has={status[n]} onSaved={refresh} />)}
      </section>

      <section>
        <SectionHead label={c.docker} />
        <SettingRow name={c.dockerStatus} hint={c.dockerHint}>
          {docker && (docker.available ? (
            <StatusMark tone="ok">{c.dockerFound(docker.version ?? "")}</StatusMark>
          ) : (
            <>
              <span className="setting-state">
                <StatusMark tone="fail">{c.dockerMissing}</StatusMark>
                <span className="small sig">{c.dockerConsequence}</span>
              </span>
              <Button onClick={() => window.klass.openDockerGuide()}>{c.dockerGuide}</Button>
            </>
          ))}
        </SettingRow>
      </section>

      <section>
        <SectionHead label={c.dataDir} />
        <SettingRow name={c.dataDirName} hint={c.dataDirHint}>
          <span className="code">{dataDir}</span>
          <Button onClick={() => window.klass.openDataDir()}>{c.openDataDir}</Button>
        </SettingRow>
      </section>

      <section>
        <SectionHead label={c.versions} />
        <p className="sec-caption">{c.versionsCaption}</p>
        {health && (
          <>
            <SettingRow name={c.versionSet}>{ko.experiments.setLabel(health.set.id, health.set.version)}</SettingRow>
            <SettingRow name={c.versionEngine}><span className="code">{health.engine_version}</span></SettingRow>
            <SettingRow name={c.versionProbe}>{health.probe_version}</SettingRow>
            <SettingRow name={c.versionPython}>{health.python}</SettingRow>
          </>
        )}
      </section>
    </main>
  );
}
