import { useEffect, useState, type FormEvent } from "react";
import type { CallMethod, ConnectInput } from "../../../preload/bridge";
import { listModels } from "../api";
import ko from "../copy/ko";
import { navigate } from "../routes";
import { Button } from "../ui/Button";
import { Chip } from "../ui/Chip";
import { FormField } from "../ui/FormField";
import { Segmented } from "../ui/Segmented";
import { ModelPicker, type ListedModel } from "./ModelPicker";

const c = ko.connect;
const METHODS = (Object.keys(c.methods) as CallMethod[]).map((value) => ({ value, label: c.methods[value] }));
// The same two URLs as engine/klass_app/endpoints.py DEFAULT_BASE.
const DEFAULT_BASE: Partial<Record<CallMethod, string>> = {
  openai_responses: "https://api.openai.com/v1",
  anthropic: "https://api.anthropic.com/v1",
};

interface Values { method: CallMethod; baseUrl: string; model: string; key: string }
const same = (a: Values, b: Values) => a.method === b.method && a.baseUrl === b.baseUrl && a.model === b.model && a.key === b.key;

/** `onConnect` resolves true once the check has started, false if the connection could not be made. */
export function ConnectForm({ busy, onConnect }: { busy: boolean; onConnect: (input: ConnectInput) => Promise<boolean> }) {
  const [method, setMethod] = useState<CallMethod>("openai_compatible");
  const [baseUrl, setBaseUrl] = useState("");
  const [model, setModel] = useState("");
  const [key, setKey] = useState("");
  const [models, setModels] = useState<ListedModel[] | null>(null);
  const [hasOpenRouter, setHasOpenRouter] = useState<boolean | null>(null);
  // What the last check was run with. The key is cleared after sending, so it counts as empty here.
  const [checked, setChecked] = useState<Values | null>(null);

  useEffect(() => {
    window.klass.secretStatus().then((s) => setHasOpenRouter(s.openrouter));
  }, []);

  function pick(next: CallMethod) {
    // Swap a default address for the next one; keep anything the user typed.
    if (!baseUrl || Object.values(DEFAULT_BASE).includes(baseUrl)) setBaseUrl(DEFAULT_BASE[next] ?? "");
    setMethod(next);
    setModels(null);
  }

  async function load() {
    try {
      setModels(await listModels(method, baseUrl, key));
    } catch {
      setModels([]); // the picker says nothing came back
    }
  }

  async function submit(e: FormEvent) {
    e.preventDefault();
    const input: ConnectInput = {
      label: model.trim(), call_method: method, base_url: isOR ? "" : baseUrl.trim(), model: model.trim(), key: key.trim() || undefined,
    };
    setChecked({ method, baseUrl, model, key: "" });
    setKey("");
    if (!(await onConnect(input))) setChecked(null);
  }

  const isOR = method === "openrouter";
  const justChecked = checked !== null && same(checked, { method, baseUrl, model, key });
  const incomplete = !model.trim() || (!isOR && !baseUrl.trim());
  return (
    <form className="connect" aria-label={c.formLabel} onSubmit={submit}>
      <FormField label={c.methodLabel} help={method === "openai_compatible" ? c.methodHint : undefined}>
        <Segmented options={METHODS} value={method} onChange={pick} label={c.methodLabel} />
      </FormField>
      {isOR ? (
        <FormField label={c.fields.url} help={c.urlHelpOR}>
          <span className="connect-static">https://openrouter.ai/api/v1</span>
        </FormField>
      ) : (
        <FormField label={c.fields.url} htmlFor="connect-url" help={c.urlHelp}>
          <input className="input" id="connect-url" value={baseUrl} placeholder="http://localhost:8000/v1" onChange={(e) => setBaseUrl(e.target.value)} />
        </FormField>
      )}
      {isOR ? (
        <FormField label={c.fields.key} help={c.keyHelpOR}>
          <span className="connect-static">
            <span className={hasOpenRouter ? "" : "sig"}>{hasOpenRouter ? c.orKeyHas : c.orKeyNone}</span>
            <Button variant="quiet" onClick={() => navigate("#/settings")}>{c.orKeyChange}</Button>
          </span>
        </FormField>
      ) : (
        <FormField label={c.fields.key} htmlFor="connect-key" help={c.keyHelp}>
          <input className="input" id="connect-key" type="password" autoComplete="off" value={key} onChange={(e) => setKey(e.target.value)} />
        </FormField>
      )}
      <FormField label={c.fields.model} htmlFor="connect-model" help={c.modelHelp}>
        <div className="connect-row">
          <input className="input" id="connect-model" value={model} onChange={(e) => setModel(e.target.value)} />
          <Button onClick={load}>{c.loadList}</Button>
        </div>
        {models && <ModelPicker models={models} onPick={(id) => { setModel(id); setModels(null); }} />}
      </FormField>
      <FormField label={c.fields.conditions} help={c.conditionsHelp}>
        <span className="connect-static">
          {c.conditions.map((t) => <Chip key={t}>{t}</Chip>)}
        </span>
      </FormField>
      <div className="connect-submit">
        <Button variant="primary" type="submit" disabled={busy || justChecked || incomplete}>{c.submit}</Button>
        {justChecked && <span className="cap">{c.checkedNote}</span>}
      </div>
    </form>
  );
}
