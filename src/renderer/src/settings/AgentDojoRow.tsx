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
    // a size that rounds below 10 MB says nothing: the version alone
    const size = env.size_bytes != null && env.size_bytes >= 10_000_000 ? mb(env.size_bytes) : null;
    return <StatusMark tone="ok">{e.ready(env.version, size)}</StatusMark>;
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
  const [refusal, setRefusal] = useState<string | null>(null);
  const installing = env?.state === "installing";
  const load = () => getAgentDojoEnv().then((j) => { if (j?.state) setEnv(j); }, () => undefined);

  useEffect(() => {
    load();
  }, []);
  useEffect(() => {
    const t = setInterval(load, installing ? 2000 : 10000);
    return () => clearInterval(t);
  }, [installing]);

  /** busy: what to say when the engine refuses because AgentDojo is running; any other failure is the generic error. */
  async function act(run: () => Promise<AdEnv>, busy?: string) {
    setRefusal(null);
    try {
      const next = await run();
      if (next?.state) setEnv(next);
    } catch (err) {
      setRefusal(busy && err instanceof ApiError && err.code === "run_active" ? busy : ko.errors.generic);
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
      {reinstalls && <Button onClick={() => act(() => installAgentDojo(again), e.reinstallBusy)}>{e.reinstall}</Button>}
      {installing && <Button onClick={() => act(cancelAgentDojoInstall)}>{ko.run.cancel}</Button>}
      {env.state === "ready" && <Button variant="quiet" onClick={() => act(removeAgentDojo, e.removeBusy)}>{e.remove}</Button>}
      {refusal && <span className="form-error">{refusal}</span>}
    </SettingRow>
  );
}
