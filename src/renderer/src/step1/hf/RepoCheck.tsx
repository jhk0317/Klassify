import { useState, type FormEvent } from "react";
import ko from "../../copy/ko";
import { reasonText } from "../../lambda/lines";
import type { HfCheck } from "../../lambda/types";
import { navigate } from "../../routes";
import { Button } from "../../ui/Button";
import { FormField } from "../../ui/FormField";
import { SettingRow } from "../../ui/SettingRow";

const c = ko.lambda;
const gb = (bytes: number) => `${(bytes / 1e9).toFixed(1)} GB`;

/** The repository input with "점검", and what the check found; blocks in the signal colour. */
export function RepoCheck({ busy, result, error, onCheck }: {
  busy: boolean; result: HfCheck | null; error: string | null; onCheck: (repo: string) => void;
}) {
  const [repo, setRepo] = useState("");
  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (repo.trim()) onCheck(repo.trim());
  };
  return (
    <>
      <form className="hf-repo" onSubmit={submit}>
        <FormField label={c.repo.label} htmlFor="hf-repo" help={c.repo.help}>
          <div className="connect-row">
            <input className="input" id="hf-repo" value={repo} placeholder={c.repo.placeholder} autoComplete="off" spellCheck={false}
              onChange={(e) => setRepo(e.target.value)} />
            <Button variant="primary" type="submit" disabled={busy || !repo.trim()}>{busy ? c.repo.checking : c.repo.check}</Button>
          </div>
        </FormField>
      </form>
      {error && <p className="sig" role="alert">{error}</p>}
      {result && <Result result={result} />}
    </>
  );
}

function Result({ result: r }: { result: HfCheck }) {
  const needsToken = r.blocks.includes("token_needed") || r.blocks.includes("token_rejected");
  return (
    <section className="panel hf-panel" aria-label={c.result.title}>
      {r.sha && (
        <>
          <SettingRow name={c.result.size}><span>{gb(r.weights_bytes)}</span></SettingRow>
          <SettingRow name={c.result.dtype}><span>{r.dtype === "bfloat16" ? "bf16" : r.dtype ?? "-"}{r.quantization ? ` (${r.quantization})` : ""}</span></SettingRow>
          <SettingRow name={c.result.files}><span>{c.result.filesCount(r.safetensors_files)}</span></SettingRow>
          <SettingRow name={c.result.architecture}><span>{r.architectures.join(", ") || r.model_type || "-"}</span></SettingRow>
          <SettingRow name={c.result.context}><span>{r.max_context === null ? "-" : r.max_context.toLocaleString("en-US")}</span></SettingRow>
          <SettingRow name={c.result.access}><span>{r.private ? c.result.private : c.result.public}</span></SettingRow>
          <SettingRow name={c.result.tools}><span>{r.tools_in_template ? c.result.toolsYes : c.result.toolsNo}</span></SettingRow>
          <SettingRow name={c.result.rev}><span className="code">rev {r.short_sha}</span></SettingRow>
          <SettingRow name={c.result.parser}><span>{r.parser ?? c.server.autoNone}</span></SettingRow>
        </>
      )}
      {r.blocks.length > 0 && (
        <div className="hf-notes">
          {r.blocks.map((code) => <p key={code} className="sig strong">{reasonText(code)}</p>)}
          {r.blocks.includes("gated_license") && <p className="sig">{c.repo.gatedHint}</p>}
          {needsToken && <div className="acts"><Button variant="quiet" onClick={() => navigate("#/settings")}>{c.repo.toSettingsToken}</Button></div>}
        </div>
      )}
      {r.warnings.length > 0 && (
        <div className="hf-notes">
          {r.warnings.map((code) => <p key={code} className="cap">{reasonText(code)}</p>)}
        </div>
      )}
    </section>
  );
}
