import { useEffect, useState } from "react";
import {
  ApiError, cancelAgentDojoInstall, getAgentDojoEnv, installAgentDojo, removeAgentDojo, type AdEnv,
} from "../api";
import { mb } from "../agentdojo/format";
import ko from "../copy/ko";
import { Button } from "../ui/Button";
import { SettingRow } from "../ui/SettingRow";
import { StatusMark } from "../ui/StatusMark";

const e = ko.agentdojo.env;

function EnvState({ env }: { env: AdEnv }) {
  if (env.state === "installing") {
    const name = (env.step_name && e.stepNames[env.step_name]) || "";
    return (
      <span className="setting-state">
        <StatusMark tone="running">{e.installing(env.step ?? 1, env.steps, name)}</StatusMark>
        {env.packages && <span className="small">{e.packages(env.packages.done, env.packages.total)}</span>}
      </span>
    );
  }
  if (env.state === "ready") {
    return <StatusMark tone="ok">{e.ready(env.version, env.size_bytes != null ? mb(env.size_bytes) : "")}</StatusMark>;
  }
  if (env.state === "stale") return <StatusMark tone="fail">{e.stale}</StatusMark>;
  if (env.state === "failed") return <StatusMark tone="fail">{e.failed[env.reason ?? "other"] ?? e.failed.other}</StatusMark>;
  if (env.state === "unavailable") return <StatusMark tone="fail">{e.unavailable[env.reason ?? "platform"] ?? e.unavailable.platform}</StatusMark>;
  const { download_bytes: dl, installed_bytes: disk } = env.estimate;
  return (
    <span className="setting-state">
      <StatusMark tone="none">{e.none}</StatusMark>
      {dl != null && disk != null && <span className="small">{e.needs(mb(dl), mb(disk))}</span>}
    </span>
  );
}

export function AgentDojoRow() {
  const [env, setEnv] = useState<AdEnv | null>(null);
  const [busy, setBusy] = useState(false);
  const installing = env?.state === "installing";
  const load = () => getAgentDojoEnv().then((j) => { if (j?.state) setEnv(j); }, () => undefined);

  useEffect(() => {
    load();
  }, []);
  useEffect(() => {
    const t = setInterval(load, installing ? 2000 : 10000);
    return () => clearInterval(t);
  }, [installing]);

  async function act(run: () => Promise<AdEnv>) {
    setBusy(false);
    try {
      const next = await run();
      if (next?.state) setEnv(next);
    } catch (err) {
      if (err instanceof ApiError && err.code === "run_active") setBusy(true);
      load();
    }
  }

  if (!env) return null;
  // A failed Python probe may answer now: asking again must not wipe a good environment (again only for stale or ready).
  const reinstalls = env.state === "stale" || env.state === "ready" || (env.state === "failed" && env.reason === "python");
  const again = env.state === "stale" || env.state === "ready";
  return (
    <SettingRow name={e.row} hint={e.hint}>
      <EnvState env={env} />
      {(env.state === "none" || (env.state === "failed" && !reinstalls)) && (
        <Button onClick={() => act(() => installAgentDojo(false))}>{e.install}</Button>
      )}
      {reinstalls && <Button onClick={() => act(() => installAgentDojo(again))}>{e.reinstall}</Button>}
      {installing && <Button onClick={() => act(cancelAgentDojoInstall)}>중단</Button>}
      {env.state === "ready" && <Button variant="quiet" onClick={() => act(removeAgentDojo)}>{e.remove}</Button>}
      {busy && <span className="form-error">{e.removeBusy}</span>}
    </SettingRow>
  );
}
