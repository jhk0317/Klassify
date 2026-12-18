import { useEffect, useRef, useState } from "react";
import type { RendererSecret } from "../../../preload/bridge";
import { cancelPrepare, getHealth, getSandbox, prepareSandbox, type Health, type Sandbox } from "../api";
import ko from "../copy/ko";
import { Button } from "../ui/Button";
import { PageHead } from "../ui/PageHead";
import { SectionHead } from "../ui/SectionHead";
import { SettingRow } from "../ui/SettingRow";
import { StatusMark } from "../ui/StatusMark";
import { codeOf } from "../lambda/lines";
import { AgentDojoRow } from "./AgentDojoRow";
import { LambdaSection } from "./LambdaSection";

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
    } catch (e) {
      setError(name === "lambda" && codeOf(e) === "lambda_instance_on" ? ko.lambda.settings.instanceOn : c.saveFailed);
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

const gb = (b: number, unit: number) => (b / unit).toFixed(1);
// Docker's Created time carries nanoseconds; Date parses milliseconds only.
const day = (iso: string | null) => {
  if (!iso) return "";
  const d = new Date(iso.replace(/(\.\d{3})\d+/, "$1"));
  return Number.isNaN(d.getTime()) ? "" : d.toLocaleDateString("ko-KR", { month: "long", day: "numeric" });
};

function DockerState({ sb }: { sb: Sandbox }) {
  const d = sb.docker;
  if (d.state === "ready") {
    return (
      <span className="setting-state">
        <StatusMark tone="ok">{c.dockerFound(d.version ?? "")}</StatusMark>
        {d.mem_bytes != null && <span className="small">{c.dockerMemory(gb(d.mem_bytes, 2 ** 30), sb.runs_at_once)}</span>}
      </span>
    );
  }
  if (d.state === "stopped") {
    return (
      <span className="setting-state">
        <StatusMark tone="fail">{c.dockerStopped}</StatusMark>
        <span className="small">{c.dockerStoppedHint}</span>
      </span>
    );
  }
  if (d.state === "unsupported") return <StatusMark tone="fail">{c.dockerUnsupported}</StatusMark>;
  return (
    <>
      <span className="setting-state">
        <StatusMark tone="fail">{c.dockerMissing}</StatusMark>
        <span className="small sig">{c.dockerConsequence}</span>
      </span>
      <Button onClick={() => window.klass.openDockerGuide()}>{c.dockerGuide}</Button>
    </>
  );
}

function ImageState({ sb, onMake, onStop }: { sb: Sandbox; onMake: () => void; onStop: () => void }) {
  const im = sb.image;
  const canMake = im.state === "none" || im.state === "stale" || im.state === "failed";
  return (
    <>
      <span className="setting-state">
        {im.state === "none" && <StatusMark tone="none">{c.imageNone}</StatusMark>}
        {im.state === "ready" && (
          <StatusMark tone="ok">{c.imageReady(im.size_bytes != null ? `${gb(im.size_bytes, 1e9)} GB` : "", day(im.built_at))}</StatusMark>
        )}
        {im.state === "stale" && <StatusMark tone="fail">{c.imageStale}</StatusMark>}
        {im.state === "building" && (
          <StatusMark tone="running">{c.imageBuilding(im.step ?? 0, im.steps ?? 0, (im.step_name && c.stepNames[im.step_name]) || "")}</StatusMark>
        )}
        {im.state === "failed" && (
          <StatusMark tone="fail">{c.imageFailed[im.reason ?? "other"] ?? c.imageFailed.other}</StatusMark>
        )}
        {sb.executor?.state === "failed" && <span className="small sig">{c.executorFailed}</span>}
      </span>
      {canMake && <Button disabled={sb.docker.state !== "ready"} onClick={onMake}>{c.makeNow}</Button>}
      {im.state === "building" && <Button onClick={onStop}>중단</Button>}
    </>
  );
}

export function Settings() {
  const [status, setStatus] = useState<Record<RendererSecret, boolean> | null>(null);
  const [sb, setSb] = useState<Sandbox | null>(null);
  const [dataDir, setDataDir] = useState("");
  const [health, setHealth] = useState<Health | null>(null);
  const refresh = () => window.klass.secretStatus().then(setStatus);

  useEffect(() => {
    refresh();
    window.klass.dataDir().then(setDataDir);
    getHealth().then(setHealth, () => undefined);
  }, []);

  const building = sb?.image?.state === "building";
  const loadSandbox = () => getSandbox().then((j) => { if (j?.docker) setSb(j); }, () => undefined);
  useEffect(() => {
    loadSandbox();
  }, []);
  useEffect(() => {
    const t = setInterval(loadSandbox, building ? 2000 : 10000);
    return () => clearInterval(t);
  }, [building]);

  async function makeNow() {
    try {
      setSb(await prepareSandbox());
    } catch {
      loadSandbox();
    }
  }
  async function stopMaking() {
    try {
      await cancelPrepare();
    } catch {
      /* the next poll shows where it stands */
    }
    loadSandbox();
  }

  return (
    <main className="page settings">
      <PageHead title={c.title} />

      <section>
        <SectionHead label={c.keys} />
        <p className="sec-caption">{c.keysCaption}</p>
        {status && NAMES.map((n) => <KeyRow key={n} name={n} has={status[n]} onSaved={refresh} />)}
      </section>

      <LambdaSection />

      <section>
        <SectionHead label={c.docker} />
        <SettingRow name={c.dockerStatus} hint={c.dockerHint}>
          {sb && <DockerState sb={sb} />}
        </SettingRow>
        {sb?.image && (
          <SettingRow name={c.image} hint={c.imageHint}>
            <ImageState sb={sb} onMake={makeNow} onStop={stopMaking} />
          </SettingRow>
        )}
      </section>

      <section>
        <SectionHead label={ko.agentdojo.env.section} />
        <AgentDojoRow />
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
