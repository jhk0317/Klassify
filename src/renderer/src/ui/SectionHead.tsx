import type { ReactNode } from "react";

/** Left: a short noun. Right: the section's state, items set apart by space, never by "·" or "/". */
export function SectionHead({ label, meta, children }: { label: string; meta?: ReactNode[]; children?: ReactNode }) {
  return (
    <div className="sec-head">
      <h2 className="h2">{label}</h2>
      {meta && meta.length > 0 && (
        <span className="meta">
          {meta.map((m, i) => <span key={i} className="cap">{m}</span>)}
        </span>
      )}
      {children}
    </div>
  );
}
