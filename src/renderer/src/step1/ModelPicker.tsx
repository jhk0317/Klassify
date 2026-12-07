import { useMemo, useState } from "react";
import ko from "../copy/ko";

export interface ListedModel { id: string; context_length: number | null }

/** "qwen/qwen3.8-27b" → maker "qwen"; a name with no maker (a local server's) goes under one group. */
function makerOf(id: string): string {
  const i = id.indexOf("/");
  return i > 0 ? id.slice(0, i) : ko.connect.picker.thisServer;
}

/** 1048576 → "1M", 262144 → "256K" (powers of two read in binary units); 1050000 → "1.05M", 200000 → "200K". */
export function contextText(n: number | null): string {
  if (!n) return "";
  const trim = (x: number) => String(Number(x.toFixed(2)));
  const powerOfTwo = n >= 1024 && Number.isInteger(Math.log2(n));
  if (powerOfTwo) return n >= 1048576 ? `${n / 1048576}M` : `${n / 1024}K`;
  return n >= 1_000_000 ? `${trim(n / 1_000_000)}M` : `${Math.round(n / 1000)}K`;
}

/** OpenRouter's "~vendor/...-latest" ids are aliases whose target moves: no use for a fixed benchmark. */
const isMovingAlias = (id: string) => id.startsWith("~");

/** Models grouped under their makers, with a search box; picking one hands its full id back. */
export function ModelPicker({ models, onPick }: { models: ListedModel[]; onPick: (id: string) => void }) {
  const [q, setQ] = useState("");
  const groups = useMemo(() => {
    const needle = q.trim().toLowerCase();
    const by = new Map<string, ListedModel[]>();
    for (const m of models) {
      if (isMovingAlias(m.id) || (needle && !m.id.toLowerCase().includes(needle))) continue;
      const k = makerOf(m.id);
      by.set(k, [...(by.get(k) ?? []), m]);
    }
    return [...by.entries()].sort(([a], [b]) => a.localeCompare(b));
  }, [models, q]);

  if (models.length === 0) return <p className="picker-empty sig small">{ko.connect.picker.none}</p>;
  return (
    <div className="picker">
      <input className="input picker-search" aria-label={ko.connect.picker.search} placeholder={ko.connect.picker.search}
        value={q} onChange={(e) => setQ(e.target.value)} />
      <div role="listbox" aria-label={ko.connect.picker.label} className="picker-list">
        {groups.map(([maker, ms]) => (
          <div key={maker} role="group" aria-label={maker} className="picker-group">
            <div className="picker-head"><h3 className="h3">{maker}</h3><span className="cap">{ko.connect.picker.count(ms.length)}</span></div>
            {ms.map((m) => (
              <div key={m.id} role="option" aria-selected={false} tabIndex={0} className="picker-row"
                onClick={() => onPick(m.id)} onKeyDown={(e) => (e.key === "Enter" || e.key === " ") && onPick(m.id)}>
                <span className="picker-id">{m.id.slice(m.id.indexOf("/") + 1)}</span>
                <span className="cap">{contextText(m.context_length)}</span>
              </div>
            ))}
          </div>
        ))}
      </div>
    </div>
  );
}
