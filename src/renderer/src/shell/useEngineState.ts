import { useEffect, useState } from "react";
import type { EngineState } from "../../../preload/bridge";

/** The engine's state from main: the current one on mount, then every change. null until the first answer. */
export function useEngineState(): EngineState | null {
  const [state, setState] = useState<EngineState | null>(null);
  useEffect(() => {
    let live = true;
    window.klass.getEngineState().then((s) => live && setState(s));
    const off = window.klass.onEngineState((s) => setState(s));
    return () => {
      live = false;
      off();
    };
  }, []);
  return state;
}
