import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, lambdaTypes, lambdaTypesForEndpoint } from "../../api";
import ko from "../../copy/ko";
import { dollars, reasonText } from "../../lambda/lines";
import type { LambdaType } from "../../lambda/types";
import { Button } from "../../ui/Button";
import { FormField } from "../../ui/FormField";

const c = ko.lambda.gpus;
export const REFRESH_MS = 30_000;
export interface Pick { type: string; region: string }

/** A type can be launched when the model fits it and some region has stock. */
const usable = (t: LambdaType) => t.fit !== "no" && t.regions.length > 0;

/** Lambda's GPU types for the checked repository, refreshed every 30 s and on "새로 고침". Keeps a still-valid choice, else
 *  takes the engine's default row. `context` is a valid max_model_len. With `endpointId` (and no repo) the table is of a
 *  stored endpoint, as a batch's relaunch needs it. */
export function GpuTable({ repo, context, endpointId, value, onChange, onTypes, refresh, disabled }: {
  repo?: string; context?: number; endpointId?: string; value: Pick | null; onChange: (pick: Pick | null) => void;
  onTypes: (types: LambdaType[]) => void; refresh: number; disabled: boolean;
}) {
  const [types, setTypes] = useState<LambdaType[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [gone, setGone] = useState<string | null>(null);
  const userPicked = useRef(false); // the engine's default is taken only until the user picks a row
  const latest = useRef({ value, onChange, onTypes });
  latest.current = { value, onChange, onTypes };
  const choose = (pick: Pick) => {
    userPicked.current = true;
    setGone(null);
    onChange(pick);
  };

  const load = useCallback(async () => {
    try {
      const { types: rows } = endpointId ? await lambdaTypesForEndpoint(endpointId) : await lambdaTypes(repo ?? "", context ?? 0);
      setTypes(rows);
      setError(null);
      const { value: now, onChange: set, onTypes: report } = latest.current;
      report(rows);
      const kept = now && rows.find((t) => t.name === now.type && usable(t));
      if (kept) {
        if (!kept.regions.includes(now.region)) set({ type: kept.name, region: kept.regions[0] });
      } else if (now && userPicked.current) {
        set(null); // never swap the user's paid choice for another: clear it and say so
        setGone(c.pickGone(now.type));
      } else if (!userPicked.current) {
        const d = rows.find((t) => t.default && usable(t));
        set(d ? { type: d.name, region: d.regions[0] } : null);
      }
    } catch (e) {
      setError(e instanceof ApiError ? reasonText(e.code) : c.loadFailed);
    }
  }, [repo, context, endpointId]);

  useEffect(() => { load(); }, [load, refresh]);
  useEffect(() => {
    const t = setInterval(load, REFRESH_MS);
    return () => clearInterval(t);
  }, [load]);

  const chosen = types?.find((t) => t.name === value?.type);
  return (
    <section className="gpus" aria-label={c.title}>
      <div className="gpus-head">
        <h2 className="h3">{c.title}</h2>
        <Button variant="quiet" onClick={load}>{c.refresh}</Button>
      </div>
      {error && <p className="sig small" role="alert">{error}</p>}
      {gone && <p className="sig small" role="status">{gone}</p>}
      {types && types.every((t) => !usable(t)) && <p className="sig small">{c.noneFit}</p>}
      {types && (
        <div className="gpus-wrap">
          <table className="gpus-table">
            <thead>
              <tr>
                <th scope="col"><span className="sr-only">{c.title}</span></th>
                <th scope="col">{c.type}</th><th scope="col">{c.memory}</th><th scope="col">{c.price}</th>
                <th scope="col">{c.regions}</th><th scope="col">{c.fit}</th><th scope="col">{c.prep}</th>
              </tr>
            </thead>
            <tbody>
              {types.map((t) => (
                <tr key={t.name} className={usable(t) ? "" : "off"}>
                  <td>
                    <input type="radio" name="gpu-type" aria-label={t.name} disabled={disabled || !usable(t)} checked={value?.type === t.name}
                      onChange={() => choose({ type: t.name, region: t.regions[0] })} />
                  </td>
                  <td><span className="strong">{t.name}</span>{t.default && <span className="cap"> {c.default}</span>}</td>
                  <td>{c.memoryCell(t.gpus, t.gpu_memory_gb)}</td>
                  <td>{t.price_cents_per_hour === null ? "-" : dollars(t.price_cents_per_hour)}</td>
                  <td>{t.regions.length ? t.regions.join(", ") : <span className="muted">{c.none}</span>}</td>
                  <td>
                    {c[t.fit]}
                    {t.fit === "no" && t.why && <div className="cap">{reasonText(t.why)}</div>}
                  </td>
                  <td>{c.prepAbout(Math.round(t.prep_seconds / 60))}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {chosen && chosen.regions.length > 0 && value && (
        <FormField label={c.region} htmlFor="gpu-region">
          <select className="input" id="gpu-region" value={value.region} disabled={disabled}
            onChange={(e) => choose({ type: chosen.name, region: e.target.value })}>
            {chosen.regions.map((r) => <option key={r} value={r}>{r}</option>)}
          </select>
        </FormField>
      )}
    </section>
  );
}
