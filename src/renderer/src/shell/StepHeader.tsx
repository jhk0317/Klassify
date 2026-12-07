import ko from "../copy/ko";
import { PublicTab, SettingsLink } from "./headerParts";

/** Inside an experiment: the way back, the experiment name, the five steps. Steps up to `reachable` (at most 3) are links. */
export function StepHeader({ experimentId, experimentName, step, reachable }: { experimentId: string; experimentName?: string; step: number; reachable: number }) {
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
          if (n <= Math.min(reachable, 3)) {
            return (
              <a key={n} href={`#/experiments/${experimentId}/${n}`} className={current ? "hd-item hd-cur" : "hd-item"} aria-current={current ? "step" : undefined}>
                {text}
              </a>
            );
          }
          const noteId = `step-later-${n}`;
          return (
            <span key={n} className={current ? "hd-item hd-cur hd-off" : "hd-item hd-off"} aria-disabled="true" aria-current={current ? "step" : undefined}
              title={ko.nav.stepLater} aria-describedby={noteId}>
              {text}
              <span id={noteId} className="sr-only">{ko.nav.stepLater}</span>
            </span>
          );
        })}
      </nav>
      <div className="hd-right">
        <PublicTab />
        <SettingsLink />
      </div>
    </header>
  );
}
