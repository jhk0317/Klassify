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
function PrepBanner({ prep, refresh }: { prep: LambdaPrep; refresh: () => Promise<void> }) {
  const { busy, failed, act } = useAction(refresh);
  const text = prep.step === null ? r.prepStarting : r.prep(Math.max(prep.step, 1), ko.lambda.steps[Math.max(prep.step, 1) - 1] ?? "");
  return (
    <>
      <p className="run-note" role="status">
        {text}
        {prep.serving_id && <> <Button disabled={busy} onClick={() => { void act(() => lambdaServingStop(prep.serving_id as string)); }}>{r.stop}</Button></>}
      </p>
      {failed && <p className="sig run-msg" role="alert">{failed}</p>}
    </>
  );
}

/** The same GPU is out of stock: pick another type and launch it for this batch. The engine carries the batch on once it
 *  is ready, so nothing resumes it here. */
function Capacity({ prep, refresh }: { prep: LambdaPrep; refresh: () => Promise<void> }) {
  const { busy, failed, act } = useAction(refresh);
  const [pick, setPick] = useState<Pick | null>(null);
  const [types, setTypes] = useState<LambdaType[]>([]);
  const [tick, setTick] = useState(0);
  const chosen = types.find((t) => t.name === pick?.type);
  return (
    <div className="run-lambda-gpus">
      <p className="sig run-note" role="status">{reasonText("no_capacity")}</p>
      <GpuTable endpointId={prep.endpoint_id} value={pick} onChange={setPick} onTypes={setTypes} refresh={tick} disabled={busy} />
      {chosen && chosen.price_cents_per_hour !== null && (
        <p className="cap">{ko.lambda.launch.billLine(chosen.gpu ?? chosen.name, dollars(chosen.price_cents_per_hour))}</p>
      )}
      <Button variant="primary" disabled={busy || !pick} onClick={() => {
        if (pick) void act(async () => { await lambdaLaunchForBatch(prep.endpoint_id, pick.type, pick.region); setTick((n) => n + 1); });
      }}>{ko.lambda.launch.button}</Button>
      {failed && <p className="sig run-msg" role="alert">{ko.lambda.launch.failed(failed)}</p>}
    </div>
  );
}

/** A GPU server that failed or stalled: its reason, and the button that starts it again (a stalled one is stopped first). */
function Failed({ prep, batchId, refresh }: { prep: LambdaPrep; batchId: string; refresh: () => Promise<void> }) {
  const { busy, failed, act } = useAction(refresh);
  const stalled = prep.reason === "stalled" && prep.serving_id !== null;
  return (
    <>
      <p className="sig run-note" role="status">
        {reasonText(prep.reason)}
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
      <p className={`${code === "lambda_queue" ? "" : "sig "}run-note`} role="status">
        {text}
        {code === "lambda_gone" && <> <Button disabled={busy} onClick={() => { void act(() => controlBatch(batchId, "resume")); }}>{r.relaunch}</Button></>}
      </p>
      {failed && <p className="sig run-msg" role="alert">{failed}</p>}
    </>
  );
}

/** Step 3's GPU server notes: the prep banners, and the pause, gone, queue and prep-failed notes with their actions. */
export function LambdaNotes({ run, refresh }: { run: RunView; refresh: () => Promise<void> }) {
  const code = run.status === "paused" ? run.note_code : null;
  const prep = run.lambda_prep ?? [];
  const batchId = run.batch_id ?? "";
  const failedCode = code === "lambda_prep_failed";
  // a failed or gone server is not being prepared: its own note says so
  const banners = failedCode || code === "lambda_gone" ? [] : prep;
  return (
    <>
      {banners.map((p) => <PrepBanner key={p.endpoint_id} prep={p} refresh={refresh} />)}
      {(code === "lambda_paused" || code === "lambda_gone" || code === "lambda_queue") && <Held code={code} batchId={batchId} refresh={refresh} />}
      {failedCode && (prep.length > 0 ? prep : [null]).map((p) =>
        p?.reason === "no_capacity"
          ? <Capacity key={p.endpoint_id} prep={p} refresh={refresh} />
          : <Failed key={p?.endpoint_id ?? "none"} prep={p ?? { endpoint_id: "", label: null, serving_id: null, state: null, step: null, reason: null }} batchId={batchId} refresh={refresh} />)}
    </>
  );
}
