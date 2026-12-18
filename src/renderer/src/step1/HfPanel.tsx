import { useEffect, useRef, useState } from "react";
import type { RendererSecret } from "../../../preload/bridge";
import {
  ApiError, getProbe, lambdaCheck, lambdaServingRetry, lambdaServingStop, lambdaStart,
  type Endpoint, type Probe,
} from "../api";
import ko from "../copy/ko";
import { dollars, reasonText } from "../lambda/lines";
import { useLambdaStatus } from "../lambda/LambdaStatus";
import type { HfCheck, LambdaType, ServingView } from "../lambda/types";
import { navigate } from "../routes";
import { Button } from "../ui/Button";
import { FormField } from "../ui/FormField";
import { SettingRow } from "../ui/SettingRow";
import { GpuTable, type Pick } from "./hf/GpuTable";
import { RepoCheck } from "./hf/RepoCheck";
import { ServingSteps } from "./hf/ServingSteps";

const c = ko.connect.hf;
const l = ko.lambda;
/** The tool-call parsers vLLM offers that the engine's parser table can pick (design §5.4). */
const PARSERS = ["hermes", "qwen3_xml", "llama3_json", "llama4_pythonic", "mistral", "openai", "glm45", "glm47", "deepseek_v3", "deepseek_v31", "granite", "granite4"];
const DEFAULT_CONTEXT = 32768; // the engine's FIT_CONTEXT_CAP

/** The code of an error: an engine error's own, or the last word of what an IPC call threw. */
const codeOf = (e: unknown) => (e instanceof ApiError ? e.code : String((e as Error)?.message ?? "").split(/:\s*/).pop() ?? "");

/** `seen`: the status poll has returned this serving at least once, so its absence later means it ended. */
interface Followed { endpoint: Endpoint; servingId: string | null; last: ServingView | null; seen: boolean }

/** The Hugging Face → Lambda path: check a repository, pick a GPU, launch, follow the seven steps, then the tool-call check. */
export function HfPanel({ onProbe }: { onProbe: (endpoint: Endpoint, probe: Probe) => void }) {
  const [keys, setKeys] = useState<Record<RendererSecret, boolean> | null>(null);
  const [result, setResult] = useState<HfCheck | null>(null);
  const [checking, setChecking] = useState(false);
  const [checkError, setCheckError] = useState<string | null>(null);
  const [parser, setParser] = useState("auto");
  const [contextText, setContextText] = useState(String(DEFAULT_CONTEXT));
  const [pick, setPick] = useState<Pick | null>(null);
  const [starting, setStarting] = useState(false);
  const [launchError, setLaunchError] = useState<string | null>(null);
  const [followed, setFollowed] = useState<Followed | null>(null);
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [types, setTypes] = useState<LambdaType[]>([]);
  const [refresh, setRefresh] = useState(0);
  const [checkId, setCheckId] = useState(0);
  const [ended, setEnded] = useState(false);
  const reread = useRef<string | null>(null);
  const handed = useRef<string | null>(null);
  const status = useLambdaStatus();

  useEffect(() => {
    window.klass.secretStatus().then(setKeys);
  }, []);

  // The serving to show: the status poll's, found by id (or by endpoint while lambdaStart gave none), else the last one seen.
  const live = status?.servings ?? [];
  const polled = followed
    ? live.find((s) => s.id === followed.servingId) ?? (followed.servingId === null ? live.find((s) => s.endpoint_id === followed.endpoint.id) : undefined)
    : undefined;
  const view: ServingView | null = followed ? polled ?? followed.last : null;

  // The poll lists only live servings: keep what it returns, and treat one it returned before and no longer lists as ended.
  useEffect(() => {
    if (!followed || !status || !Array.isArray(status.servings)) return;
    if (polled) {
      if (polled !== followed.last || !followed.seen) setFollowed({ ...followed, servingId: polled.id, last: polled, seen: true });
    } else if (followed.seen) {
      setFollowed(null);
      setEnded(true);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [status]);

  // A serving that failed at step 1 holds no instance: back to the table, read again (spec 5.3).
  const noInstance = view?.state === "failed" && view.steps[0]?.status === "fail";
  useEffect(() => {
    if (noInstance && view && reread.current !== view.id) {
      reread.current = view.id;
      setRefresh((n) => n + 1);
    }
  }, [noInstance, view]);

  const probeId = view?.probe_id ?? null;
  useEffect(() => {
    if (!followed || !probeId || handed.current === probeId) return;
    handed.current = probeId;
    getProbe(probeId).then((p) => onProbe(followed.endpoint, p)).catch(() => { handed.current = null; });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [probeId, followed]);

  if (!keys) return null;

  async function runCheck(repo: string) {
    setChecking(true);
    setCheckError(null);
    try {
      const r = await lambdaCheck(repo);
      setResult(r);
      setParser("auto");
      setPick(null);
      setCheckId((n) => n + 1);
      setContextText(String(r.max_context ?? DEFAULT_CONTEXT)); // the model's own maximum (spec 5.2)
    } catch (e) {
      setResult(null);
      setCheckError(reasonText(codeOf(e)));
    } finally {
      setChecking(false);
    }
  }

  const minContext = result?.min_context ?? 0;
  const maxContext = result?.max_context ?? DEFAULT_CONTEXT;
  const context = /^\d+$/.test(contextText.trim()) ? Number(contextText) : NaN;
  const contextOk = context >= minContext && context <= maxContext;
  const launchable = !!result?.sha && result.blocks.length === 0;
  const effective = !result ? null : parser === "auto" ? result.parser : parser === "none" ? null : parser;
  const chosenType = pick ? types.find((t) => t.name === pick.type) : undefined;
  const inFlight = !!followed && view?.state !== "ready" && !noInstance;

  async function launch() {
    if (!result?.sha || !pick || !contextOk) return;
    setStarting(true);
    setLaunchError(null);
    setActionError(null);
    setEnded(false);
    try {
      const { endpoint, serving } = await lambdaStart({
        repo: result.repo, revision: result.sha, max_model_len: context,
        tool_call_parser: effective, parser_auto: parser === "auto" && result.parser !== null,
        reasoning_parser: result.reasoning_parser, // R-P4-16: the model family's, whatever tool parser is chosen
        instance_type: pick.type, region: pick.region,
      });
      handed.current = null;
      // A null serving: the engine was between reserving the launch and writing its row; the status poll supplies it.
      setFollowed({ endpoint, servingId: serving?.id ?? null, last: serving, seen: false });
    } catch (e) {
      const code = codeOf(e);
      setLaunchError(l.launch.failed(reasonText(code)));
      if (code === "no_capacity") setRefresh((n) => n + 1); // back to the table, read again
    } finally {
      setStarting(false);
    }
  }

  async function act(run: () => Promise<void>) {
    setBusy(true);
    setActionError(null);
    try {
      await run();
    } catch (e) {
      const code = codeOf(e);
      if (code === "serving_not_found") setFollowed(null);
      else setActionError(code === "terminate_failed" ? reasonText(code) : l.progress.actionFailed(reasonText(code)));
    } finally {
      setBusy(false);
    }
  }
  const end = () => act(async () => { await lambdaServingStop(view!.id); setFollowed(null); });
  const retry = () => act(async () => {
    const next = await lambdaServingRetry(view!.id);
    setFollowed((f) => f && { ...f, servingId: next.id, last: next, seen: false });
  });

  return (
    <div className="hf">
      <p className="muted">{c.what}</p>
      {!keys.lambda && (
        <>
          <div className="panel hf-panel">
            <SettingRow name={c.lambdaKey}>
              <span className="sig">{ko.settings.none}</span>
              <Button variant="quiet" onClick={() => navigate("#/settings")}>{c.toSettings}</Button>
            </SettingRow>
            <SettingRow name={c.hfToken} hint={c.hfTokenHint}>
              <span className={keys.huggingface ? "" : "muted"}>{keys.huggingface ? ko.settings.has : ko.settings.none}</span>
            </SettingRow>
          </div>
          <p className="sig strong">{c.noLambda}</p>
        </>
      )}
      {keys.lambda && (
        <>
          <RepoCheck busy={checking} result={result} error={checkError} onCheck={runCheck} />
          {result && launchable && (
            <>
              <GpuTable key={checkId} repo={result.repo} onTypes={setTypes} refresh={refresh} context={contextOk ? context : Math.min(Math.max(context || 0, minContext), maxContext)}
                value={pick} onChange={setPick} disabled={inFlight} />
              <section className="hf-server" aria-label={l.server.title}>
                <FormField label={l.server.parser} htmlFor="hf-parser" help={l.server.parserHelp}>
                  <select className="input" id="hf-parser" value={parser} disabled={inFlight} onChange={(e) => setParser(e.target.value)}>
                    <option value="auto">{result.parser ? l.server.auto(result.parser) : l.server.autoNone}</option>
                    <option value="none">{l.server.none}</option>
                    {PARSERS.map((p) => <option key={p} value={p}>{p}</option>)}
                  </select>
                </FormField>
                <FormField label={l.server.context} htmlFor="hf-context"
                  help={contextOk ? l.server.contextHelp(minContext, maxContext) : undefined}
                  error={contextOk ? undefined : l.server.contextHelp(minContext, maxContext)}>
                  <input className="input" id="hf-context" inputMode="numeric" value={contextText} disabled={inFlight}
                    onChange={(e) => setContextText(e.target.value)} />
                </FormField>
              </section>
              <div className="hf-launch">
                <div className="acts">
                  <Button variant="primary" disabled={starting || inFlight || !pick || !contextOk} onClick={launch}>
                    {starting ? l.launch.starting : l.launch.button}
                  </Button>
                </div>
                <p className="small strong">{chosenType ? l.launch.billLine(`${chosenType.gpus}× ${chosenType.gpu} ${chosenType.gpu_memory_gb} GB`, chosenType.price_cents_per_hour === null ? "-" : dollars(chosenType.price_cents_per_hour)) : l.launch.bill}</p>
                <p className="cap">{l.launch.tunnel}</p>
              </div>
              {launchError && <p className="sig" role="alert">{launchError}</p>}
            </>
          )}
          {ended && !followed && <p className="small" role="status">{l.progress.ended}</p>}
          {followed && (
            <ServingSteps view={view} busy={busy} error={actionError} onStop={end} onRetry={retry} onTerminate={end} />
          )}
        </>
      )}
    </div>
  );
}
