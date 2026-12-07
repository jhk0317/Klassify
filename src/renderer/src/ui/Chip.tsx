import type { ReactNode } from "react";

export function Chip({ tone = "plain", children }: { tone?: "plain" | "sig"; children: ReactNode }) {
  return <span className={tone === "sig" ? "chip sig" : "chip"}>{children}</span>;
}
