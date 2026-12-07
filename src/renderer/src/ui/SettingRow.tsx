import type { ReactNode } from "react";

/** Name and hint on the left, the control on the right. */
export function SettingRow({ name, hint, children }: { name: string; hint?: ReactNode; children?: ReactNode }) {
  return (
    <div className="setting-row" data-row>
      <div className="setting-text">
        <div className="setting-name">{name}</div>
        {hint && <div className="cap">{hint}</div>}
      </div>
      <div className="setting-control">{children}</div>
    </div>
  );
}
