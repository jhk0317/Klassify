import { useId } from "react";
import type { ReactNode } from "react";

/**
 * A label above the input (give the input class "input"), help and error below.
 * Without htmlFor the value is not a control (chips, fixed text): the label text
 * becomes the accessible name of a group around the children.
 */
export function FormField({ label, htmlFor, help, error, children }: {
  label: string;
  htmlFor?: string;
  help?: ReactNode;
  error?: ReactNode;
  children: ReactNode;
}) {
  const labelId = useId();
  return (
    <div className="form-field">
      {htmlFor ? <label htmlFor={htmlFor}>{label}</label> : <span className="field-label" id={labelId}>{label}</span>}
      {htmlFor ? children : <div role="group" aria-labelledby={labelId}>{children}</div>}
      {help && <p className="cap">{help}</p>}
      {error && <p className="form-error" role="alert">{error}</p>}
    </div>
  );
}
