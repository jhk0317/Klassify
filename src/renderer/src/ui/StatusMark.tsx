import type { ReactNode } from "react";

export type Tone = "ok" | "fail" | "running" | "none";

/** A 10px dot plus words: colour never carries the state alone. */
export function StatusMark({ tone, children }: { tone: Tone; children: ReactNode }) {
  return (
    <span className={`mark ${tone}`}>
      <i aria-hidden="true" />
      {children}
    </span>
  );
}
