import type { ScorecardModel } from "../api";
import ko from "../copy/ko";
import { Button } from "../ui/Button";
import { Chip } from "../ui/Chip";
import type { Retry } from "./useRetry";

const r = ko.report;
const day = (iso: string | null) => (iso ? new Date(iso).toLocaleDateString("ko-KR") : null);

export const needsRunState = (models: ScorecardModel[]) => models.some((m) => m.partial || m.batches.length >= 2);

/** Per model: a partial run offers the rest, a run split over several batches lists their dates. */
export function RunState({ models, retry }: { models: ScorecardModel[]; retry: Retry }) {
  const shown = models.filter((m) => m.partial || m.batches.length >= 2);
  return (
    <ul className="rp-state">
      {shown.map((m) => {
        const dates = m.batches.map((b) => day(b.created_at)).filter((d): d is string => d !== null);
        return (
          <li key={m.endpoint_id}>
            <span className="rp-state-name">{m.label}</span>
            {m.partial && <Chip>{r.notePartial}</Chip>}
            {m.batches.length >= 2 && <span className="cap">{`${r.split} ${dates.join(", ")}`}</span>}
            {m.partial && (
              <Button disabled={retry.busy === `${m.endpoint_id}:rest`} onClick={() => retry.run(m.endpoint_id, "rest")}>
                {`${m.label} ${r.runRest(m.retry.rest)}`}
              </Button>
            )}
          </li>
        );
      })}
    </ul>
  );
}
