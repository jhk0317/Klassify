import { useState } from "react";
import { controlBatch, lambdaLaunchForBatch, lambdaServingStop, type RunView } from "../api";
import ko from "../copy/ko";
import { codeOf, dollars, reasonText } from "../lambda/lines";
import type { LambdaPrep, LambdaType } from "../lambda/types";
import { GpuTable, type Pick } from "../step1/hf/GpuTable";
import { Button } from "../ui/Button";

const r = ko.run.lambda;

/** A press that calls the engine and then asks for a fresh run view; one at a time, and what failed is said out loud. */
function useAction(refresh: () => Promise<void>) {
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState<string | null>(null);
  async function act(work: () => Promise<unknown>) {
    if (busy) return;
    setBusy(true);
    setFailed(null);
    try {
      await work();
    } catch (e) {
      setFailed(ko.lambda.progress.actionFailed(reasonText(codeOf(e))));
    }
    await refresh();
    setBusy(false);
  }
  return { busy, failed, act };
}

/** One banner per GPU server being prepared: plain, as the sandbox's. 중단 stops that serving. */
function PrepBanner({ prep, tag, refresh }: { prep: LambdaPrep; tag: string; refresh: () => Promise<void> }) {
  const { busy, failed, act } = useAction(refresh);
  const text = prep.step === null ? r.prepStarting : r.prep(Math.max(prep.step, 1), ko.lambda.steps[Math.max(prep.step, 1) - 1] ?? "");
  return (
    <>
      <p className="run-note" role="status">
        {tag}{text}
        {prep.serving_id && <> <Button disabled={busy} onClick={() => { void act(() => lambdaServingStop(prep.serving_id as string)); }}>{r.stop}</Button></>}
      </p>
      {failed && <p className="sig run-msg" role="alert">{failed}</p>}
    </>
  );
}

/** A GPU table of a stored endpoint and the button that launches the chosen type for a batch. The engine carries a waiting
 *  batch on once the server is ready; nothing is resumed here. `onLaunched` runs after a launch the engine took. */
export function GpuLaunch({ endpointId, refresh, onLaunched }: { endpointId: string; refresh: () => Promise<void>; onLaunched?: () => void }) {
  const { busy, failed, act } = useAction(refresh);
  const [pick, setPick] = useState<Pick | null>(null);
  const [types, setTypes] = useState<LambdaType[]>([]);
  const [tick, setTick] = useState(0);
  const chosen = types.find((t) => t.name === pick?.type);
  return (
    <div className="run-lambda-gpus">
      <GpuTable endpointId={endpointId} value={pick} onChange={setPick} onTypes={setTypes} refresh={tick} disabled={busy} />
      {chosen && chosen.price_cents_per_hour !== null && (
        <p className="cap">{ko.lambda.launch.billLine(chosen.gpu ?? chosen.name, dollars(chosen.price_cents_per_hour))}</p>
      )}
      <Button variant="primary" disabled={busy || !pick} onClick={() => {
        if (pick) void act(async () => { await lambdaLaunchForBatch(endpointId, pick.type, pick.region); setTick((n) => n + 1); onLaunched?.(); });
      }}>{ko.lambda.launch.button}</Button>
      {failed && <p className="sig run-msg" role="alert">{ko.lambda.launch.failed(failed)}</p>}
    </div>
  );
}

/** The same GPU is out of stock: say so, then pick another type and launch it for this batch. */
function Capacity({ prep, tag, refresh }: { prep: LambdaPrep; tag: string; refresh: () => Promise<void> }) {
  return (
    <div>
      <p className="sig run-note" role="status">{tag}{reasonText("no_capacity")}</p>
      <GpuLaunch endpointId={prep.endpoint_id} refresh={refresh} />
    </div>
  );
}

/** A GPU server that failed or stalled: its reason, and the button that starts it again (a stalled one is stopped first). */
function Failed({ prep, tag, batchId, refresh }: { prep: LambdaPrep; tag: string; batchId: string; refresh: () => Promise<void> }) {
  const { busy, failed, act } = useAction(refresh);
  const stalled = prep.reason === "stalled" && prep.serving_id !== null;
  return (
    <>
      <p className="sig run-note" role="status">
        {tag}{reasonText(prep.reason)}
        {" "}
        <Button disabled={busy} onClick={() => {
          void act(async () => {
            if (stalled) await lambdaServingStop(prep.serving_id as string);
            await controlBatch(batchId, "resume");
          });
        }}>{stalled ? r.stopRelaunch : r.relaunch}</Button>
      </p>
      {failed && <p className="sig run-msg" role="alert">{failed}</p>}
    </>
  );
}

/** The batch's note when the run is held for a GPU server (lambda_gone, lambda_paused, lambda_queue), with 다시 띄우기 for a gone one. */
function Held({ code, batchId, refresh }: { code: "lambda_paused" | "lambda_gone" | "lambda_queue"; batchId: string; refresh: () => Promise<void> }) {
  const { busy, failed, act } = useAction(refresh);
  const text = { lambda_paused: r.paused, lambda_gone: r.gone, lambda_queue: r.queue }[code];
  return (
    <>
      <p className={`${code === "lambda_gone" ? "sig " : ""}run-note`} role="status">
        {text}
        {code === "lambda_gone" && <> <Button disabled={busy} onClick={() => { void act(() => controlBatch(batchId, "resume")); }}>{r.relaunch}</Button></>}
      </p>
      {failed && <p className="sig run-msg" role="alert">{failed}</p>}
    </>
  );
}

const LAUNCHING = ["launching", "booting", "connecting", "preparing", "downloading", "starting", "checking"];
const NONE: LambdaPrep = { endpoint_id: "", label: null, serving_id: null, state: null, step: null, reason: null };

/** Step 3's GPU server notes. The batch note says what the batch waits for; each `lambda_prep` entry is a Lambda endpoint
 *  that is not ready, so what to say about it is decided from the entry itself. */
export function LambdaNotes({ run, refresh }: { run: RunView; refresh: () => Promise<void> }) {
  const code = run.status === "paused" ? run.note_code : null;
  const prep = run.lambda_prep ?? [];
  const batchId = run.batch_id ?? "";
  const tag = (p: LambdaPrep) => (prep.length > 1 && p.label ? `${p.label}: ` : "");
  const banner = (p: LambdaPrep) => (p.state !== null && LAUNCHING.includes(p.state)) || (code === "lambda_prep" && p.state === null);
  const broken = (p: LambdaPrep) => p.reason !== null || p.state === "failed" || p.state === "stalled";
  // Nothing of its own to say about any entry (none listed, or one that is ending): the batch's note, with its reason
  // (the note reads "...could not be prepared: <reason>"), so the paused batch always has 다시 띄우기.
  const own = prep.filter((p) => !banner(p) && broken(p));
  const noteReason = (run.note ?? "").split(/:\s*/).slice(1).join(": ") || null;
  const failures = code !== "lambda_prep_failed" ? []
    : own.length > 0 ? own
    : prep.some(banner) ? [] : [{ ...NONE, reason: noteReason }];
  return (
    <>
      {prep.filter(banner).map((p) => <PrepBanner key={p.endpoint_id} prep={p} tag={tag(p)} refresh={refresh} />)}
      {(code === "lambda_paused" || code === "lambda_gone" || code === "lambda_queue") && <Held code={code} batchId={batchId} refresh={refresh} />}
      {failures.map((p) =>
        p.reason === "no_capacity" && p.endpoint_id
          ? <Capacity key={p.endpoint_id} prep={p} tag={tag(p)} refresh={refresh} />
          : <Failed key={p.endpoint_id || "none"} prep={p} tag={tag(p)} batchId={batchId} refresh={refresh} />)}
    </>
  );
}
