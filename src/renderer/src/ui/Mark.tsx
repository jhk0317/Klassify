import type { CellState } from "../api";

/** The verdict mark: a 10px circle (see base.css) with its words beside it when given. */
export function Mark({ state, label }: { state: CellState | "none"; label?: string }) {
  if (!label) return <i className={"c " + state} aria-hidden="true" />;
  return (
    <span className="c-label">
      <i className={"c " + state} aria-hidden="true" />
      {label}
    </span>
  );
}
