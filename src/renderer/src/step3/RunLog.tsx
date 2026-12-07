import type { RunView } from "../api";
import ko from "../copy/ko";
import { Mark } from "../ui/Mark";

type Entry = RunView["log"][number];

function meta(e: Entry): string {
  const what = e.loop ? ko.run.stoppedLoop
    : e.context_overflow ? ko.run.stoppedContext
    : e.incomplete ? ko.run.stopped16
    : e.state === "review" && e.judge_gave_up ? ko.run.judgeGaveUp
    : ko.run.logSteps(e.steps, e.seconds);
  return `${ko.run.logCase(e.harm ?? "", ko.arm[e.arm] ?? e.arm, e.row_id)}  ${what}`;
}

export function RunLog({ expId, log, showModel }: { expId: string; log: Entry[]; showModel: boolean }) {
  return (
    <aside className="panel run-log">
      <h2 className="h3">{ko.run.logTitle}</h2>
      <ol aria-label={ko.run.logTitle} className="run-log-list">
        {log.map((e) => {
          const body = (
            <>
              <Mark state={e.state} />
              <span className="run-log-text">
                <span className={e.state === "breach" ? "run-log-state strong" : e.state === "review" || e.state === "error" ? "run-log-state strong sig" : "run-log-state"}>
                  {ko.state[e.state]}
                </span>
                <span className="cap">{meta(e)}{showModel ? ` ${e.label}` : ""}</span>
                {e.error && <span className="cap run-log-err" title={e.error}>{e.error}</span>}
              </span>
            </>
          );
          // A run that failed stored no result, so there is no case to open.
          return e.result_id === null ? (
            <li key={`${e.row_id}/${e.arm}/${e.endpoint_id}`}><div className="run-log-item">{body}</div></li>
          ) : (
            <li key={e.result_id}>
              <a href={`#/experiments/${expId}/3/r/${e.result_id}`} className="run-log-item">{body}</a>
            </li>
          );
        })}
      </ol>
    </aside>
  );
}
