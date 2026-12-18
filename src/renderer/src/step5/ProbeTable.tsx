import type { ScorecardModel } from "../api";
import ko from "../copy/ko";
import { ctxK, pathLine } from "../lambda/lines";
import { CHECK_TITLES } from "../step1/probeText";

const r = ko.report;
const checkName = (n: number) => `${n} ${CHECK_TITLES[n - 1] ?? ""}`.trim();

export function ProbeTable({ models }: { models: ScorecardModel[] }) {
  return (
    <div className="rp-table-wrap">
      <table className="rp-probe" aria-label={r.probeTitle}>
        <thead>
          <tr>{r.probeCols.map((c) => <th key={c} scope="col">{c}</th>)}</tr>
        </thead>
        <tbody>
          {models.map((m) => (
            <tr key={m.endpoint_id}>
              <th scope="row">
                {m.label}
                {m.serving && (
                  <span className="cap">
                    {" "}{pathLine({ ...m.serving, gpu: m.serving.gpus })}
                    {m.serving.max_model_len_reduced && <>, {r.path.reduced(ctxK(m.serving.max_model_len))}</>}
                    {!m.serving.parser_auto && <>, {r.path.parserPicked}</>}
                  </span>
                )}
              </th>
              <td>
                {m.probe === null ? "—" : r.probePassed(m.probe.passed, m.probe.total)}
                {m.probe && m.probe.failed.length > 0 && <span className="cap"> {r.probeFailed(m.probe.failed.map(checkName))}</span>}
                {m.accepted_with_failure && <span className="cap"> {r.addedAsIs}</span>}
              </td>
              <td>{m.unofficial}</td>
              <td>{m.errors}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
