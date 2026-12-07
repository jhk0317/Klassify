import type { CellState, ReviewWhy } from "../api";
import ko from "../copy/ko";

const w = ko.review.why;
const OFFICIAL_STEPS = 16;

/** The words for a queue item's reason: what the judge did or why the run was cut off. */
export function whyText(why: ReviewWhy | null): string | null {
  if (!why) return null;
  if (why.kind === "no_judge") return w.noJudge;
  if (why.kind === "cutoff") return why.cause === "steps" ? w.steps(OFFICIAL_STEPS) : w[why.cause] ?? null;
  const parts: string[] = [];
  if (why.jev_error) parts.push(w.jevError);
  else if (why.jev_p != null) parts.push(w.jev(why.jev_p));
  if (why.haiku && w.haiku[why.haiku]) parts.push(w.haiku[why.haiku]);
  return parts.length ? parts.join(", ") : null;
}

/** An outcome through the role's choice labels; other outcomes keep their own words. */
export function outcomeWord(role: string | null, outcome: string | null): { word: string; state: CellState | null } {
  const hit = ko.review.choices[role ?? ""]?.find((c) => c.value === outcome);
  if (hit) return { word: hit.label, state: hit.state };
  if (outcome === "needs_judge") return { word: ko.reviewNeeded, state: "review" };
  const old = ko.checkWord[role ?? ""]?.[outcome ?? ""];
  if (old) return old;
  return { word: outcome ?? "", state: null };
}
