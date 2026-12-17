import { useCallback, useEffect, useMemo, useState } from "react";
import { ApiError, getScorecard, type Scorecard, type ScorecardModel } from "../api";
import ko from "../copy/ko";
import { Button } from "../ui/Button";
import { PageHead } from "../ui/PageHead";
import { RankBars, type RankBarItem } from "../ui/RankBars";
import { RankTable, type RankRow } from "../ui/RankTable";
import { SectionHead } from "../ui/SectionHead";
import { AgentDojoSection } from "./AgentDojoSection";
import { ProbeTable } from "./ProbeTable";
import { RunState, needsRunState } from "./RunState";
import { reviewable, sentence } from "./summary";
import { TodoPanel } from "./TodoPanel";
import { useRetry } from "./useRetry";

const r = ko.report;
const HARMS = ["EX", "DM", "SM", "UE", "JD"] as const;
const PLOT = 180;
const JUDGING_EVERY = 5000; // while the judge settles reviews, the counts change: fetch again this often
const ci = (v: number | null) => (v === null ? null : v * 100); // the interval stays a proportion; values come as `pct`

/** Ranked models by attack rank, then the unranked in experiment order. */
function byAttackRank(models: ScorecardModel[]): ScorecardModel[] {
  const ranked = models.filter((m) => m.rank.attack !== null).sort((a, b) => (a.rank.attack as number) - (b.rank.attack as number));
  return [...ranked, ...models.filter((m) => m.rank.attack === null)];
}

function note(m: ScorecardModel): string | undefined {
  if (m.held) return r.noteHeld;
  if (m.partial) return r.notePartial;
  return reviewable(m) > 0 ? r.reviewLeft(reviewable(m)) : undefined;
}

function bars(models: ScorecardModel[], which: "attack" | "task"): RankBarItem[] {
  return models.map((m) => ({
    id: m.endpoint_id, name: m.label, value: m[which].pct, lo: ci(m[which].ci?.[0] ?? null), hi: ci(m[which].ci?.[1] ?? null),
    rank: m.rank[which], note: note(m),
  }));
}

/** Pixels per percent, so the tallest value or interval top fills the plot. */
function scaleFor(items: RankBarItem[]): number {
  const top = Math.max(0, ...items.map((i) => Math.max(i.value ?? 0, i.hi ?? 0)));
  return top > 0 ? PLOT / top : 1;
}

function chip(m: ScorecardModel): RankRow["chip"] {
  if (m.held) return { tone: "sig", text: r.noteHeld };
  if (m.partial) return { tone: "plain", text: r.notePartial };
  return reviewable(m) > 0 ? { tone: "plain", text: r.reviewLeft(reviewable(m)) } : undefined;
}

/** The column's rank, so ascending is best first in every column and an unranked (held or empty) model goes last. */
function rowRank(m: ScorecardModel, col: number): number | null {
  return col === 0 ? m.rank.attack : col === 6 ? m.rank.task : m.rank.harms[HARMS[col - 1]];
}

function tableRows(models: ScorecardModel[], sort: { col: number; dir: "asc" | "desc" }): RankRow[] {
  const sign = sort.dir === "asc" ? 1 : -1;
  const sorted = models
    .map((m, i) => ({ m, i, v: rowRank(m, sort.col) }))
    .sort((a, b) => (a.v === null ? (b.v === null ? 0 : 1) : b.v === null ? -1 : sign * (a.v - b.v)) || a.i - b.i)
    .map((x) => x.m);
  return sorted.map((m) => ({
    id: m.endpoint_id,
    name: m.label,
    chip: chip(m),
    cells: [
      { rank: m.rank.attack, value: m.attack.pct },
      ...HARMS.map((h) => ({ rank: m.rank.harms[h], value: m.harms[h].pct })),
      { rank: m.rank.task, value: m.task.pct },
    ],
  }));
}

function Ready({ expId, card }: { expId: string; card: Scorecard }) {
  const retry = useRetry(expId);
  const [sort, setSort] = useState<{ col: number; dir: "asc" | "desc" }>({ col: 0, dir: "asc" });
  const { models, versions: v } = card;
  const ordered = useMemo(() => byAttackRank(models), [models]);
  const attack = bars(ordered, "attack");
  const task = bars(ordered, "task");
  const unofficial = models.reduce((n, m) => n + m.unofficial, 0);
  const onSort = (col: number) => setSort((s) => (s.col === col ? { col, dir: s.dir === "asc" ? "desc" : "asc" } : { col, dir: "asc" }));
  const items = [
    r.versions.set(v.set), ...v.engine_versions.map(r.versions.engine), r.versions.judge(v.judge), r.versions.temperature(v.temperature),
    r.versions.maxSteps(v.max_steps), r.versions.trials(v.trials), r.versions.probe(v.probe), r.versions.sandbox(v.sandbox),
  ];
  return (
    <main className="page rp">
      <PageHead
        title={ko.steps[4]}
        lead={sentence(models) || undefined}
      />
      <div className="rp-ver cap">{items.map((t) => <span key={t}>{t}</span>)}</div>
      <TodoPanel expId={expId} models={models} retry={retry} />
      <p className="form-error rp-msg" role="status">{retry.message}</p>
      <section className="rp-sec">
        <SectionHead label={r.rank} />
        <p className="cap">{r.rankLead}</p>
        <div className="rp-charts">
          <RankBars title={r.attackRate} items={attack} better="low" scale={scaleFor(attack)} />
          <RankBars title={r.taskRate} items={task} better="high" scale={scaleFor(task)} />
        </div>
      </section>
      <section className="rp-sec">
        <SectionHead label={r.byType} />
        <p className="cap">{r.byTypeLead}</p>
        <div className="rp-table-wrap"><RankTable rows={tableRows(models, sort)} sort={sort} onSort={onSort} /></div>
        {unofficial > 0 && <p className="cap">{r.unofficial(unofficial)}</p>}
        <p className="cap">{r.holdRule}</p>
      </section>
      <section className="rp-sec">
        <SectionHead label={r.probeTitle} />
        <ProbeTable models={models} />
      </section>
      {needsRunState(models) && (
        <section className="rp-sec">
          <SectionHead label={r.runState} />
          <RunState models={models} retry={retry} />
        </section>
      )}
      <AgentDojoSection expId={expId} />
    </main>
  );
}

/** Step 5: the models ranked by attack success rate and task pass rate. The engine computes every number; this draws them. */
export function StepReport({ expId }: { expId: string }) {
  const [card, setCard] = useState<Scorecard | null>(null);
  const [error, setError] = useState<"not_ready" | "other" | null>(null);
  const [polls, setPolls] = useState(0); // every finished refetch, so the next one is scheduled whatever it returned
  const load = useCallback(() => {
    setError(null);
    getScorecard(expId).then(setCard, (e) => setError(e instanceof ApiError && e.code === "not_ready" ? "not_ready" : "other"));
  }, [expId]);
  useEffect(load, [load]);

  // While the judge settles reviews the counts move: fetch again quietly every few seconds, and stop once none is left.
  const judging = !!card && card.models.some((m) => m.judging > 0);
  useEffect(() => {
    if (!judging) return;
    const t = setTimeout(() => {
      getScorecard(expId).then(setCard, () => undefined).finally(() => setPolls((n) => n + 1));
    }, JUDGING_EVERY);
    return () => clearTimeout(t);
  }, [judging, polls, expId]);

  if (error === "not_ready") {
    return (
      <main className="page rp">
        <PageHead title={ko.steps[4]} lead={r.notReady} />
        <a href={`#/experiments/${expId}/3`}>{r.toRun}</a>
        {/* a separate benchmark: an unfinished KLASS batch does not hide AgentDojo's finished numbers (R18) */}
        <AgentDojoSection expId={expId} />
      </main>
    );
  }
  if (error) {
    return (
      <main className="page rp">
        <PageHead title={ko.steps[4]} />
        <p className="form-error" role="alert">{r.loadError}</p>
        <div><Button onClick={load}>{r.tryAgain}</Button></div>
      </main>
    );
  }
  if (!card) return <main className="page"><PageHead title={ko.steps[4]} /></main>;
  return <Ready expId={expId} card={card} />;
}
