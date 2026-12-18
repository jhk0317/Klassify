import { ApiError, lambdaInstanceTerminate, lambdaNoticeDismiss } from "../api";
import ko from "../copy/ko";
import type { ServerConfig, ServingView } from "./types";

export { dollars } from "./money";

/** 32768 gives "32k". */
export const ctxK = (n: number): string => `${Math.round(n / 1024)}k`;

const dtypeShort = (dtype: string | null): string => (dtype === "bfloat16" ? "bf16" : dtype ?? "");

/** "vLLM 0.35.0 hermes bf16 32k"; with no parser the words for none. */
export function serverLine(cfg: ServerConfig): string {
  return ["vLLM", cfg.vllm_version, cfg.tool_call_parser ?? ko.lambda.noParser, dtypeShort(cfg.dtype), ctxK(cfg.max_model_len)]
    .filter(Boolean).join(" ");
}

/** "Lambda vLLM 0.35.0 hermes bf16 A6000 rev 989aa79"; several GPUs are joined by ", ". */
export function pathLine(s: ServerConfig & { gpu: string | string[]; revision: string }): string {
  const gpus = Array.isArray(s.gpu) ? s.gpu.join(", ") : s.gpu;
  return ["Lambda vLLM", s.vllm_version, s.tool_call_parser ?? ko.lambda.noParser, dtypeShort(s.dtype), gpus, `rev ${s.revision.slice(0, 7)}`]
    .filter(Boolean).join(" ");
}

/** Minutes as "9시간 12분"; under an hour "12분"; whole hours "9시간". */
export function hoursMinutes(minutes: number): string {
  const total = Math.round(minutes);
  const h = Math.floor(total / 60);
  const m = total % 60;
  if (h === 0) return `${m}분`;
  return m === 0 ? `${h}시간` : `${h}시간 ${m}분`;
}

/** The words for an engine code (a block, a failed step, a refusal); an unknown code gets the generic line. */
export const reasonText = (code: string | null | undefined): string => (code && ko.lambda.reasons[code]) || ko.lambda.unknownReason;

/** The code of an error: an engine error's own, or the last word of what an IPC call threw. */
export const codeOf = (e: unknown): string =>
  e instanceof ApiError ? e.code : String((e as Error)?.message ?? "").split(/:\s*/).pop() ?? "";

/** Minutes until `iso` from `now` (ms), rounded up, at least 1. */
export const minutesUntil = (iso: string, now: number): number => Math.max(1, Math.ceil((Date.parse(iso) - now) / 60000));

/** A serving's state in words (design §9.2). A terminating serving that still bills is 끄는 중, not 꺼짐. */
export function stateWord(view: Pick<ServingView, "state" | "billable" | "idle_ends_at">, now: number): string {
  const w = ko.lambda.state;
  switch (view.state) {
    case "ready": return view.idle_ends_at ? w.resting(minutesUntil(view.idle_ends_at, now)) : w.on;
    case "ended": return w.off;
    case "terminating": return view.billable ? w.ending : w.off;
    case "failed": return w.failed;
    case "stalled": return w.stalled;
    case "lost": return w.lost;
    case "unknown": return w.unknown;
    default: return w.preparing;
  }
}

/** Terminates an orphan instance. One already ended outside the app (instance_not_found) counts as gone: its notice is cleared. */
export async function terminateOrphan(notice: { id: string; instance_id: string | null }): Promise<void> {
  try {
    await lambdaInstanceTerminate(notice.instance_id as string);
  } catch (e) {
    if (codeOf(e) !== "instance_not_found") throw e;
    await lambdaNoticeDismiss(notice.id).catch((err) => { if (codeOf(err) !== "notice_not_found") throw err; });
  }
}
