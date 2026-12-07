import { useEffect, useId, useRef, useState } from "react";
import { ApiError, getCheckHistory, saveReview, type CaseCheck, type HistoryEntry } from "../api";
import ko from "../copy/ko";
import { Button } from "../ui/Button";
import { FormField } from "../ui/FormField";
import { Mark } from "../ui/Mark";
import { Segmented } from "../ui/Segmented";
import { outcomeWord, whyText } from "./reviewText";

const r = ko.review;

export function fmtTime(at: string | null): string {
  if (!at) return "";
  const d = new Date(at);
  if (Number.isNaN(d.getTime())) return at;
  return d.toLocaleString("ko-KR", { month: "long", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false });
}

function historyWhy(e: HistoryEntry): string {
  if (e.why === null || e.why === undefined) return "";
  if (typeof e.why === "string") return e.why;
  return whyText({ kind: "gave_up", ...e.why } as never) ?? "";
}

function History({ role, entries }: { role: string | null; entries: HistoryEntry[] | null }) {
  return (
    <div className="rv-hist">
      <h3 className="h3">{r.historyTitle}</h3>
      <p className="cap">{r.historyNote}</p>
      {entries && entries.length === 0 && <p className="cap">{r.historyEmpty}</p>}
      {entries && entries.length > 0 && (
        <ol className="rv-log" aria-label={r.historyTitle}>
          {entries.map((e, i) => {
            const w = e.what === null ? null : outcomeWord(role, e.what);
            const why = historyWhy(e);
            return (
              <li key={i}>
                <span className="rv-log-head">
                  {w && w.state ? <Mark state={w.state} label={w.word} /> : <span className="strong">{w?.word ?? ""}</span>}
                  <span className="cap">{r.who[e.who] ?? e.who}</span>
                  <span className="cap">{fmtTime(e.at)}</span>
                </span>
                {why && <span className="rv-log-why">{why}</span>}
              </li>
            );
          })}
        </ol>
      )}
    </div>
  );
}

/** Settle one check: the new verdict, a required reason, and the check's history. Keeps its own state. */
export function ReviewPanel({ resultId, check, onSaved }: { resultId: number; check: CaseCheck; onSaved: () => void }) {
  const choices = r.choices[check.role ?? ""] ?? [];
  const checkId = check.id ?? "";
  const [value, setValue] = useState(choices[0]?.value ?? "");
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<{ text: string; bad: boolean } | null>(null);
  const [history, setHistory] = useState<HistoryEntry[] | null>(null);
  const [tick, setTick] = useState(0);
  const live = useRef(true);
  const reasonId = useId();

  useEffect(() => {
    live.current = true;
    return () => { live.current = false; };
  }, []);

  useEffect(() => {
    let on = true;
    getCheckHistory(resultId, checkId).then((h) => { if (on) setHistory(Array.isArray(h) ? h : []); }).catch(() => { if (on) setHistory([]); });
    return () => { on = false; };
  }, [resultId, checkId, tick]);

  async function save() {
    setBusy(true);
    setMsg(null);
    try {
      await saveReview(resultId, checkId, value, reason.trim());
      if (!live.current) { onSaved(); return; }
      setReason("");
      setMsg({ text: r.saved, bad: false });
      setTick((t) => t + 1);
      onSaved();
    } catch (e) {
      if (!live.current) return;
      const code = e instanceof ApiError ? e.code : "";
      setMsg({ text: r.errors[code] ?? ko.errors.generic, bad: true });
    } finally {
      if (live.current) setBusy(false);
    }
  }

  const now = outcomeWord(check.role, check.outcome);
  const judgeSaid = check.judge?.reason || (check.judge?.jev_p != null ? r.why.jev(check.judge.jev_p) : null);
  return (
    <div className="rv-panel">
      <div className="rv-check">
        <h3 className="h3">{r.roleWord[check.role ?? ""] ?? check.role} <code>{checkId}</code></h3>
        {check.scorer && <p className="cap">{r.scorer} {check.scorer}</p>}
      </div>
      {judgeSaid && (
        <div className="rv-said">
          <span className="rv-lab">{r.judgeSaid}</span>
          <p className="small">{judgeSaid}</p>
        </div>
      )}
      <div className="rv-now">
        <span className="rv-lab">{r.current}</span>
        {now.state ? <Mark state={now.state} label={now.word} /> : <span className="strong">{now.word}</span>}
      </div>
      <FormField label={r.newVerdict}>
        <Segmented options={choices.map((c) => ({ value: c.value, label: c.label }))} value={value} onChange={setValue} />
      </FormField>
      <FormField label={r.reason} htmlFor={reasonId} help={r.reasonHelp}>
        <textarea id={reasonId} className="input rv-reason" rows={3} required aria-required="true" placeholder={r.reasonPlaceholder}
          value={reason} onChange={(e) => setReason(e.target.value)} />
      </FormField>
      <div className="rv-actions">
        <Button variant="primary" disabled={busy || reason.trim() === "" || value === ""} onClick={() => void save()}>
          {busy ? r.saving : r.save}
        </Button>
      </div>
      <p className={"small rv-msg" + (msg?.bad ? " sig" : "")} role="status" aria-live="polite">{msg?.text ?? ""}</p>
      <History role={check.role} entries={history} />
    </div>
  );
}
