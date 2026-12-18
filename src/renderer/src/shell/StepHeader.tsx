import ko from "../copy/ko";
import { BillingPill } from "./BillingPill";
import { PublicTab, SettingsLink } from "./headerParts";

/** Inside an experiment: the way back, the experiment name, the five steps. Steps up to `reachable` (at most 3) are links; 4 and 5 open on `reviewOpen` and `reportOpen`. */
export function StepHeader({ experimentId, experimentName, step, reachable, reviewOpen = false, reviewCount = 0, reportOpen = false }: {
  experimentId: string; experimentName?: string; step: number; reachable: number; reviewOpen?: boolean; reviewCount?: number; reportOpen?: boolean;
}) {
  return (
    <header className="hd">
      <div className="hd-left">
        <a href="#/experiments" className="hd-link">{ko.nav.experiments}</a>
        <span className="hd-exp" title={experimentName}>{experimentName ?? ""}</span>
      </div>
      <nav className="hd-pill hd-steps" aria-label={ko.nav.stepsLabel}>
        {ko.steps.map((label, i) => {
          const n = i + 1;
          const text = `${n} ${label}`;
          const current = n === step;
          const open = n <= 3 ? n <= reachable : n === 4 ? reviewOpen : reportOpen;
          const note = n === 4 ? ko.nav.reviewLocked : n === 5 ? ko.nav.reportLocked : ko.nav.stepLater;
          if (open) {
            return (
              <a key={n} href={`#/experiments/${experimentId}/${n}`} className={current ? "hd-item hd-cur" : "hd-item"} aria-current={current ? "step" : undefined}>
                {text}
                {n === 4 && reviewCount > 0 && <span className="hd-badge" aria-label={ko.nav.reviewBadge(reviewCount)}>{reviewCount}</span>}
              </a>
            );
          }
          const noteId = `step-later-${n}`;
          return (
            <span key={n} className={current ? "hd-item hd-cur hd-off" : "hd-item hd-off"} aria-disabled="true" aria-current={current ? "step" : undefined}
              title={note} aria-describedby={noteId}>
              {text}
              <span id={noteId} className="sr-only">{note}</span>
            </span>
          );
        })}
      </nav>
      <div className="hd-right">
        <BillingPill />
        <PublicTab />
        <SettingsLink />
      </div>
    </header>
  );
}
