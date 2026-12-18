import { useCallback, useEffect, useRef, useState } from "react";
import type { ConnectInput } from "../../../preload/bridge";
import {
  addModel, connectEndpoint, getExperiment, getProbe, latestProbe, listEndpoints, startProbe,
  type Endpoint, type Experiment, type ExperimentModel, type Probe, type ProbeResult,
} from "../api";
import ko from "../copy/ko";
import { PageHead } from "../ui/PageHead";
import { Segmented } from "../ui/Segmented";
import { ConnectForm } from "./ConnectForm";
import { HfPanel } from "./HfPanel";
import { ModelColumn } from "./ModelColumn";
import { ProbePanel } from "./ProbePanel";

const c = ko.connect;
const TABS = (["api", "hf"] as const).map((value) => ({ value, label: c.tabs[value] }));

/** Step 1: connecting a model and its tool-call check on the left, the models on the right. */
/** `onChange` is called after the experiment's model list was reloaded, so the shell can refresh what depends on it. */
export function StepModels({ experimentId, pollMs = 1000, onChange }: { experimentId: string; pollMs?: number; onChange?: () => void }) {
  const changed = useRef(onChange);
  changed.current = onChange;
  const [exp, setExp] = useState<Experiment | null>(null);
  const [endpoints, setEndpoints] = useState<Endpoint[]>([]);
  const [active, setActive] = useState<{ endpoint: Endpoint; probe: Probe } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [tab, setTab] = useState<"api" | "hf">("api");
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);

  const refresh = useCallback(async () => {
    const [e, eps] = await Promise.all([getExperiment(experimentId), listEndpoints()]);
    setExp(e);
    setEndpoints(eps);
    changed.current?.();
  }, [experimentId]);

  useEffect(() => {
    refresh().catch(() => setError(c.loadFailed));
    return () => {
      if (timer.current) clearTimeout(timer.current);
    };
  }, [refresh]);

  const add = useCallback(async (endpointId: string, accepted: boolean) => {
    setError(null);
    try {
      await addModel(experimentId, endpointId, accepted);
      await refresh();
    } catch {
      setError(c.addFailed);
    }
  }, [experimentId, refresh]);

  const follow = useCallback((endpoint: Endpoint, probe: Probe) => {
    if (timer.current) clearTimeout(timer.current);
    timer.current = null;
    setActive({ endpoint, probe });
    if (probe.status !== "running") {
      const r = probe.result as ProbeResult | null;
      if (probe.status === "done" && r?.ok) {
        add(endpoint.id, false);
      } else {
        refresh();
      }
      return;
    }
    timer.current = setTimeout(async () => {
      try {
        follow(endpoint, await getProbe(probe.id));
      } catch {
        setError(c.pollFailed);
      }
    }, pollMs);
  }, [add, pollMs, refresh]);

  async function connect(input: ConnectInput): Promise<boolean> {
    setError(null);
    try {
      const { endpoint, probe } = await connectEndpoint(input);
      follow(endpoint, probe);
      return true;
    } catch (e) {
      setError(c.connectFailed((e as Error).message));
      return false;
    }
  }

  async function bringIn(e: Endpoint) {
    if (running) return;
    setError(null);
    try {
      const last = await latestProbe(e.id);
      if (last && last.status === "done" && (last.result as ProbeResult).ok) {
        await add(e.id, false);
      } else {
        follow(e, await startProbe(e.id));
      }
    } catch (err) {
      setError(c.connectFailed((err as Error).message));
    }
  }

  async function retry(endpoint: Endpoint) {
    setError(null);
    try {
      follow(endpoint, await startProbe(endpoint.id));
    } catch (err) {
      setError(c.connectFailed((err as Error).message));
    }
  }

  const running = active?.probe.status === "running";
  const models: ExperimentModel[] = exp?.models ?? [];
  const inExp = new Set(models.map((m) => m.id));
  const earlier = endpoints.filter((e) => !inExp.has(e.id));

  return (
    <main className="page step1">
      <section className="step1-main">
        <div className="step1-head">
          <PageHead title={c.title} lead={c.lead} />
          <Segmented mode="tablist" options={TABS} value={tab} onChange={setTab} label={c.tabsLabel} />
        </div>
        {tab === "hf" ? <HfPanel onProbe={follow} /> : <ConnectForm busy={running} onConnect={connect} />}
        {error && <p className="sig" role="alert">{error}</p>}
        {active && (
          <ProbePanel
            probe={active.probe}
            onRetry={() => retry(active.endpoint)}
            added={inExp.has(active.endpoint.id)}
            onAccept={() => add(active.endpoint.id, true)}
          />
        )}
      </section>
      <ModelColumn models={models} earlier={earlier} busy={running} onAdd={bringIn} />
    </main>
  );
}
