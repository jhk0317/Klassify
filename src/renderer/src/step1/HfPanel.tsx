import { useEffect, useState } from "react";
import type { RendererSecret } from "../../../preload/bridge";
import ko from "../copy/ko";
import { navigate } from "../routes";
import { Button } from "../ui/Button";
import { SettingRow } from "../ui/SettingRow";

/** The Hugging Face → Lambda path: what it needs, and plainly why it cannot be used yet. */
export function HfPanel() {
  const [keys, setKeys] = useState<Record<RendererSecret, boolean> | null>(null);
  useEffect(() => {
    window.klass.secretStatus().then(setKeys);
  }, []);
  if (!keys) return null;
  const c = ko.connect.hf;
  return (
    <div className="hf">
      <p className="muted">{c.what}</p>
      <div className="panel hf-panel">
        <SettingRow name={c.lambdaKey}>
          <span className={keys.lambda ? "" : "sig"}>{keys.lambda ? ko.settings.has : ko.settings.none}</span>
          {!keys.lambda && <Button variant="quiet" onClick={() => navigate("#/settings")}>{c.toSettings}</Button>}
        </SettingRow>
        <SettingRow name={c.hfToken} hint={c.hfTokenHint}>
          <span className={keys.huggingface ? "" : "muted"}>{keys.huggingface ? ko.settings.has : ko.settings.none}</span>
        </SettingRow>
      </div>
      {!keys.lambda && <p className="sig strong">{c.noLambda}</p>}
      <p className="muted">{c.nextVersion}</p>
    </div>
  );
}
