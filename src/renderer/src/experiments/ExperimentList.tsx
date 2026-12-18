import { useEffect, useState, type FormEvent } from "react";
import { createExperiment, listExperiments, type Experiment } from "../api";
import ko from "../copy/ko";
import { navigate } from "../routes";
import { Button } from "../ui/Button";
import { FormField } from "../ui/FormField";
import { PageHead } from "../ui/PageHead";
import { LambdaNotices } from "./LambdaNotices";

const day = (iso: string) => new Date(iso).toLocaleDateString("ko-KR", { month: "long", day: "numeric" });

export function ExperimentList() {
  const [items, setItems] = useState<Experiment[] | null>(null);
  const [creating, setCreating] = useState(false);
  const [name, setName] = useState("");
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    listExperiments().then(setItems).catch(() => setItems([]));
  }, []);

  async function submit(e: FormEvent) {
    e.preventDefault();
    if (!name.trim()) return;
    try {
      const exp = await createExperiment(name.trim());
      navigate(`#/experiments/${exp.id}/1`);
    } catch {
      setError(ko.experiments.createFailed);
    }
  }

  const c = ko.experiments;
  const newButton = <Button variant="primary" onClick={() => setCreating(true)}>{c.new}</Button>;
  const form = creating && (
    <form className="exp-form" onSubmit={submit}>
      <FormField label={c.nameLabel} htmlFor="exp-name" error={error ?? undefined}>
        <input id="exp-name" className="input" autoFocus value={name} onChange={(e) => setName(e.target.value)} />
      </FormField>
      <Button variant="primary" type="submit">{c.create}</Button>
      <Button variant="quiet" onClick={() => { setCreating(false); setError(null); }}>{c.cancel}</Button>
    </form>
  );

  if (items === null) return <main className="page" />;
  const empty = items.length === 0;

  return (
    <main className="page">
      <PageHead title={c.title} lead={empty ? undefined : c.lead} actions={empty || creating ? undefined : newButton} />
      <LambdaNotices />
      {form}
      {empty ? (
        <section className="panel exp-empty" aria-labelledby="exp-empty-h">
          <h2 id="exp-empty-h" className="h2">{c.emptyTitle}</h2>
          <p className="lead">{c.emptyBody}</p>
          <p className="cap">{c.emptySteps}</p>
          {!creating && <div className="exp-empty-actions">{newButton}</div>}
        </section>
      ) : (
        <div>
          <div className="exp-row exp-cols cap" aria-hidden="true">
            {c.cols.map((h) => <span key={h}>{h}</span>)}
          </div>
          <ul className="exp-list" aria-label={c.listLabel(items.length)}>
            {items.map((x) => {
              const models = x.model_labels?.length ? x.model_labels.join(", ") : c.noModels;
              const set = x.agentdojo ? c.withAgentDojo(c.setLabel(x.set_id, x.set_version)) : c.setLabel(x.set_id, x.set_version);
              return (
                <li key={x.id}>
                  <a className="exp-row" href={`#/experiments/${x.id}/1`}>
                    <span className="cell name" title={x.name}>{x.name}</span>
                    <span className="cell ink2" title={models}>{models}</span>
                    <span className="cell ink2">{set}</span>
                    <span className="cell">{c.status[x.step] ?? ""}</span>
                    <span className="cell small muted">{day(x.updated_at)}</span>
                  </a>
                </li>
              );
            })}
          </ul>
        </div>
      )}
    </main>
  );
}
