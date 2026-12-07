import { useEffect, useState } from "react";

export type Route =
  | { name: "experiments" }
  | { name: "step"; id: string; step: number }
  | { name: "case"; id: string; resultId: string }
  | { name: "settings" };

export function parseHash(hash: string): Route {
  const parts = hash.replace(/^#\/?/, "").split("/").filter(Boolean);
  if (parts[0] === "settings") return { name: "settings" };
  if (parts[0] === "experiments" && parts[1] && parts[2] === "3" && parts[3] === "r" && parts[4]) {
    return { name: "case", id: parts[1], resultId: parts[4] };
  }
  if (parts[0] === "experiments" && parts[1]) return { name: "step", id: parts[1], step: Number(parts[2] ?? 1) || 1 };
  return { name: "experiments" };
}

export function navigate(hash: string): void {
  window.location.hash = hash;
}

export function useRoute(): Route {
  const [route, setRoute] = useState(() => parseHash(window.location.hash));
  useEffect(() => {
    const on = () => setRoute(parseHash(window.location.hash));
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  return route;
}
