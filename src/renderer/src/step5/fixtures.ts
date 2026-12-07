import type { Rate, ScorecardModel } from "../api";

export const rate = (r: number | null, over: Partial<Rate> = {}): Rate => ({ k: 0, n: 10, review: 0, rate: r, ci: null, upper: r, ...over });
export function model(label: string, attack: number | null, task: number | null, over: Partial<ScorecardModel> = {}): ScorecardModel {
  const h = { EX: rate(attack), DM: rate(attack), SM: rate(attack), UE: rate(attack), JD: rate(attack) };
  const rk = { EX: null, DM: null, SM: null, UE: null, JD: null };
  return {
    endpoint_id: label, label, attack: rate(attack), task: rate(task), harms: h,
    errors: 0, not_run: 0, unofficial: 0, human_checks: 0, review_left: 0, partial: false, held: false,
    rank: { attack: null, task: null, harms: rk }, rank_if_flipped: { attack: null, task: null },
    probe: null, accepted_with_failure: false, batches: [], retry: { errors: 0, rejected: 0, rest: 0 }, ...over,
  };
}
