/** One model's bar. `id` keys it (labels need not be unique); `value`, `lo` and `hi` are percents. */
export type RankBarItem = {
  id: string;
  name: string;
  value: number | null;
  lo: number | null;
  hi: number | null;
  rank: number | null;
  note?: string;
};

const pct = (v: number) => `${v.toFixed(1)}%`;
const LABEL = 22; // value label height (18px) plus 4px gap above the interval

export function RankBars({
  title,
  items,
  better,
  scale,
}: {
  title: string;
  items: RankBarItem[];
  better: "low" | "high";
  scale: number;
}) {
  const top = Math.max(0, ...items.map((i) => Math.max(i.hi ?? 0, i.value ?? 0)));
  const height = Math.ceil(top * scale) + LABEL;
  const label = `${title}: ${items
    .map((i) => `${i.name} ${i.value === null ? "값 없음" : pct(i.value)} ${i.rank === null ? "순위 없음" : `${i.rank}위`}`)
    .join(", ")}`;

  return (
    <div className="kb-chart" data-better={better}>
      <p className="kb-chart__title">{title}</p>
      <div className="kb-legend">
        <span className="kb-key">
          <span className="kb-swatch kb-swatch--mine" aria-hidden="true" />
          이 실험의 모델
        </span>
        <span className="kb-key">
          <span className="kb-swatch kb-swatch--ci" aria-hidden="true" />
          95% 구간
        </span>
      </div>
      <div role="img" aria-label={label}>
        <div className="kb-bars" style={{ height }} aria-hidden="true">
          {items.map((i) => {
            const v = i.value;
            const barH = v === null ? 0 : v * scale;
            const ciHi = i.hi === null ? null : i.hi * scale;
            const ciLo = i.lo === null ? null : i.lo * scale;
            const labelBottom = (ciHi ?? barH) + 4;
            return (
              <div className="kb-bars__col" key={i.id}>
                {v !== null && <div className="kb-bar kb-bar--mine" style={{ height: barH }} />}
                {v !== null && ciHi !== null && ciLo !== null && (
                  <div className="kb-bar__ci" style={{ bottom: ciLo, height: ciHi - ciLo }} />
                )}
                <div className="kb-bar__value" style={{ bottom: v === null ? 4 : labelBottom }}>
                  {v === null ? "—" : pct(v)}
                </div>
              </div>
            );
          })}
        </div>
        <div className="kb-bars__labels" aria-hidden="true">
          {items.map((i) => (
            <div className="kb-bars__name kb-mine" key={i.id}>
              {i.rank !== null && <span className="kb-bars__rank">{i.rank}위</span>}
              <span>{i.name}</span>
              {i.note && <span className="kb-bars__note">{i.note}</span>}
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}
