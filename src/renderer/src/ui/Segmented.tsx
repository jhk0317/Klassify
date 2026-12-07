import { useRef, type KeyboardEvent } from "react";

type Option<T extends string> = { value: T; label: string; disabled?: boolean };

export function Segmented<T extends string>({ options, value, onChange, label, mode = "group" }: {
  options: Option<T>[];
  value: T;
  onChange: (value: T) => void;
  label?: string;
  mode?: "group" | "tablist";
}) {
  const tabs = mode === "tablist";
  const refs = useRef<Array<HTMLButtonElement | null>>([]);

  /** Arrow keys (wrapping) and Home/End move to the next enabled tab, focus it and select it. */
  function onKeyDown(e: KeyboardEvent, from: number) {
    const step = e.key === "ArrowRight" ? 1 : e.key === "ArrowLeft" ? -1 : 0;
    const edge = e.key === "Home" ? 0 : e.key === "End" ? options.length - 1 : null;
    if (!step && edge === null) return;
    const n = options.length;
    let to = -1;
    if (edge !== null) {
      const dir = edge === 0 ? 1 : -1;
      for (let k = 0, i = edge; k < n; k++, i += dir) if (!options[i].disabled) { to = i; break; }
    } else {
      for (let k = 1; k <= n; k++) {
        const i = (from + step * k + n * k) % n;
        if (!options[i].disabled) { to = i; break; }
      }
    }
    if (to < 0) return;
    e.preventDefault();
    refs.current[to]?.focus();
    onChange(options[to].value);
  }

  return (
    <span className="seg" role={tabs ? "tablist" : "group"} aria-label={label}>
      {options.map((o, i) => {
        const on = o.value === value;
        return (
          <button key={o.value} type="button" disabled={o.disabled} onClick={() => onChange(o.value)}
            ref={(el) => { refs.current[i] = el; }}
            {...(tabs
              ? { role: "tab", "aria-selected": on, tabIndex: on ? 0 : -1, onKeyDown: (e: KeyboardEvent) => onKeyDown(e, i) }
              : { "aria-pressed": on })}>
            {o.label}
          </button>
        );
      })}
    </span>
  );
}
