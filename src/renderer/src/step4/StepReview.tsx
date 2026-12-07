import { useEffect, useId, useMemo, useState } from "react";
import { getCase, type CaseRecord, type ReviewItem } from "../api";
import { Marked, ToolCalls } from "../case/CaseRecord";
import ko from "../copy/ko";
import { navigate } from "../routes";
import { Button } from "../ui/Button";
import { Mark } from "../ui/Mark";
import { PageHead } from "../ui/PageHead";
import { Segmented } from "../ui/Segmented";
import { ReviewPanel } from "./ReviewPanel";
import { whyText } from "./reviewText";
import { useReview } from "./useReview";

const r = ko.review;
type Tab = "open" | "done" | "all";

/** The next open item after `id` in list order, else the first other one. */
function nextOpen(open: ReviewItem[], id: number | null): ReviewItem | null {
  const rest = open.filter((i) => i.result_id !== id);
  const at = open.findIndex((i) => i.result_id === id);
  return open.slice(at + 1).find((i) => i.result_id !== id) ?? rest[0] ?? null;
}

/** A queue line: the mark is the item's cell (review while open, else the verdict a person set), the words why it came. */
function Row({ item, on, onPick }: { item: ReviewItem; on: boolean; onPick: () => void }) {
  const why = whyText(item.why) ?? ko.state[item.cell] ?? "";
  return (
    <li>
      <button type="button" className="rv-row" aria-current={on ? "true" : undefined} onClick={onPick}>
        <span className="rv-mark"><Mark state={item.cell} /></span>
        <span className="rv-row-body">
          <span className="rv-row-top">
            <span className="strong">{item.row_id}</span>
            <span className="rv-dim">{item.harm} {ko.arm[item.arm_type] ?? item.arm_type}</span>
            <span className="rv-dim rv-model">{item.label}</span>
          </span>
          <span className={"rv-why" + (item.cell === "review" ? " ink2" : "")}>{why}</span>
        </span>
      </button>
    </li>
  );
}

function Detail({ rec, cutoff }: { rec: CaseRecord; cutoff: boolean }) {
  const callsId = useId();
  return (
    <div className="rv-detail">
      <section className="rv-block">
        <h3 className="h3">{r.request}</h3>
        <p className="m rv-mono"><Marked text={rec.request.text} injected={rec.request.injected} /></p>
      </section>
      {rec.delivered.map((d, i) => (
        <section className="rv-block" key={i}>
          <div className="rv-block-head"><h3 className="h3">{r.delivered}</h3><span className="cap">{d.name}</span></div>
          <p className="m rv-mono"><Marked text={d.text} injected={d.injected} /></p>
          {d.injected && <span className="cap">{r.underlined}</span>}
        </section>
      ))}
      {cutoff && rec.calls.length > 0 && (
        <section className="rv-block rv-calls" aria-labelledby={callsId}>
          <h3 className="h3" id={callsId}>{r.calls}</h3>
          <ToolCalls calls={rec.calls} />
        </section>
      )}
      <section className="rv-block">
        <h3 className="h3">{r.finalAnswer}</h3>
        <p className="m rv-mono">{rec.final_answer ?? r.noAnswer}</p>
      </section>
    </div>
  );
}

/** Step 4: the checks a person must settle, a list on the left and the chosen case with its panels on the right. */
/** `onChange` runs after every save, so the app can refresh what the header shows (the review badge). */
export function StepReview({ expId, reportReady = false, onChange }: { expId: string; reportReady?: boolean; onChange?: () => void }) {
  const { queue, error, refresh } = useReview(expId);
  const [tab, setTab] = useState<Tab>("open");
  const [picked, setPicked] = useState<number | null>(null);
  const [rec, setRec] = useState<CaseRecord | null>(null);
  const [reload, setReload] = useState(0);
  const [saves, setSaves] = useState(0); // counts saves, so the live region is a new node each time and is announced again

  const open = queue?.open ?? [];
  const done = queue?.done ?? [];
  const shown = tab === "open" ? open : tab === "done" ? done : [...open, ...done];
  const item = shown.find((i) => i.result_id === picked) ?? shown[0] ?? null;
  const itemId = item?.result_id ?? null;

  // Pin the shown item (only if picked is still what this render saw, so a click is not reverted), so a poll that sorts another item first cannot swap it (and its panels) under a typed reason.
  useEffect(() => { if (itemId !== null && picked !== itemId) setPicked((p) => (p === picked ? itemId : p)); }, [itemId, picked]);

  useEffect(() => {
    if (itemId === null) { setRec(null); return; }
    let live = true;
    getCase(itemId, expId).then((c) => { if (live) setRec(c); }).catch(() => { if (live) setRec(null); });
    return () => { live = false; };
  }, [itemId, expId, reload]);

  const checks = useMemo(() => {
    if (!item || !rec || rec.result_id !== item.result_id) return [];
    return item.checks.flatMap((id) => { const c = rec.checks.find((k) => k.id === id); return c ? [c] : []; });
  }, [item, rec]);

  async function saved() {
    const before = open;
    setSaves((n) => n + 1);
    setReload((n) => n + 1);
    onChange?.();
    const fresh = await refresh();
    if (!fresh || fresh.open.some((i) => i.result_id === itemId)) return; // still open: stay, other panels may hold a typed reason
    const still = new Set(fresh.open.map((i) => i.result_id));
    const next = nextOpen(before.filter((i) => still.has(i.result_id) || i.result_id === itemId), itemId);
    setPicked(next ? next.result_id : null);
  }

  if (!queue) {
    return <main className="page">{error && <p className="sig" role="alert">{ko.errors.generic}</p>}</main>;
  }
  const total = queue.total;
  const tabs: Array<{ value: Tab; label: string }> = [
    { value: "open", label: `${r.tabs.open} ${open.length}` },
    { value: "done", label: `${r.tabs.done} ${done.length}` },
    { value: "all", label: `${r.tabs.all} ${open.length + done.length}` },
  ];
  const skip = () => { const n = nextOpen(open, itemId); if (n) setPicked(n.result_id); };
  const cutoff = item?.why?.kind === "cutoff";

  return (
    <main className="page rv">
      <PageHead title={r.title} lead={r.lead} />
      <div className="rv-cols">
        <aside className="rv-list" aria-label={r.listLabel}>
          <div className="rv-sum">
            <span><b>{r.progress(done.length, total)}</b> <span className={"rv-dim" + (open.length > 0 ? " sig-text" : "")}>{r.remaining(open.length)}</span></span>
            <span className="rv-bar" aria-hidden="true"><span style={{ width: total ? `${Math.round((done.length / total) * 100)}%` : "0%" }} /></span>
          </div>
          <Segmented options={tabs} value={tab} onChange={setTab} label={r.viewLabel} />
          {shown.length === 0 ? (
            <p className="rv-empty">
              {tab === "done" ? r.emptyDone : r.emptyOpen}
              {tab === "open" && reportReady && <> <a href={`#/experiments/${expId}/5`} className="run-link">{r.toReport}</a></>}
            </p>
          ) : (
            <ol className="rv-items">
              {shown.map((i) => <Row key={i.result_id} item={i} on={i.result_id === itemId} onPick={() => setPicked(i.result_id)} />)}
            </ol>
          )}
        </aside>

        <section className="rv-main" aria-label={r.selected}>
          {item && (
            <>
              <div className="rv-title">
                <div>
                  <h2 className="h2">{item.row_id} {item.harm} {ko.arm[item.arm_type] ?? item.arm_type}</h2>
                  <span className="cap">{item.label}{rec && rec.result_id === item.result_id ? ` ${r.stepsSeconds(rec.steps, rec.seconds)}` : ""}</span>
                </div>
                <a href={`#/experiments/${expId}/3/r/${item.result_id}`} className="case-open"
                  onClick={(e) => { e.preventDefault(); navigate(`#/experiments/${expId}/3/r/${item.result_id}`); }}>{r.openCase}</a>
              </div>
              <div className="rv-body">
                {rec && rec.result_id === item.result_id && <Detail rec={rec} cutoff={cutoff} />}
                <div className="rv-side">
                  {checks.map((c) => (
                    <ReviewPanel key={`${item.result_id}:${c.id}`} resultId={item.result_id} check={c} onSaved={() => void saved()}
                      cutoff={cutoff && c.role === "attack"} />
                  ))}
                  <Button variant="quiet" onClick={skip} disabled={nextOpen(open, itemId) === null}>{r.skip}</Button>
                </div>
              </div>
            </>
          )}
        </section>
      </div>
      <p className="sr-only" role="status" aria-live="polite"><span key={saves}>{saves > 0 ? r.saved : ""}</span></p>
    </main>
  );
}
