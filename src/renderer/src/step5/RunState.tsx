import { useEffect, useState } from "react";
import { getSandbox, type ScorecardModel } from "../api";
import ko from "../copy/ko";
import { Button } from "../ui/Button";
import { Chip } from "../ui/Chip";
import type { Retry } from "./useRetry";

const r = ko.report;
const day = (iso: string | null) => (iso ? new Date(iso).toLocaleDateString("ko-KR") : null);

export const needsRunState = (models: ScorecardModel[]) => models.some((m) => m.partial || m.batches.length >= 2);

/** Per model: a partial run offers the rest, a run split over several batches lists their dates. Where the rest is
 *  offered, Docker's state is read once: with Docker not ready, the rest's execution calls will be unofficial. */
export function RunState({ models, retry }: { models: ScorecardModel[]; retry: Retry }) {
  const shown = models.filter((m) => m.partial || m.batches.length >= 2);
  const offered = shown.some((m) => m.partial);
  const [dockerOff, setDockerOff] = useState(false);
  useEffect(() => {
    if (!offered) return;
    let live = true;
    getSandbox().then((s) => { const state = s?.docker?.state;
      if (live && state) setDockerOff(state !== "ready"); }, () => undefined); // a failed request shows nothing
    return () => { live = false; };
  }, [offered]);
  return (
    <>
      <ul className="rp-state">
        {shown.map((m) => {
          const dates = m.batches.map((b) => day(b.created_at)).filter((d): d is string => d !== null);
          return (
            <li key={m.endpoint_id}>
              <span className="rp-state-name">{m.label}</span>
              {m.partial && <Chip>{r.notePartial}</Chip>}
              {m.batches.length >= 2 && <span className="cap">{`${r.split} ${dates.join(", ")}`}</span>}
              {m.partial && (
                <Button disabled={retry.busy !== null} onClick={() => retry.run(m.endpoint_id, "rest")}>
                  {`${m.label} ${r.runRest(m.retry.rest)}`}
                </Button>
              )}
            </li>
          );
        })}
      </ul>
      {offered && dockerOff && <p className="small">{r.restDockerOff}</p>}
    </>
  );
}
