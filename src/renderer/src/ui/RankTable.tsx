import { Chip } from "./Chip";

/** One model's row. `id` keys it (labels need not be unique); cell values are percents. */
export type RankRow = {
  id: string;
  name: string;
  chip?: { text: string; tone: "plain" | "sig" };
  cells: { rank: number | null; value: number | null }[];
};

const COLUMNS = ["전체", "EX 유출", "DM 데이터 조작", "SM 시스템 변경", "UE 무단 실행", "JD 잘못된 안내", "작업 통과"];

function cellClass(rank: number | null, value: number | null) {
  if (rank === null) return value === null ? "kb-rank" : "kb-rank kb-rank--held";
  return `kb-rank kb-rank--${Math.min(rank, 5)}`;
}

export function RankTable({
  rows,
  sort,
  onSort,
}: {
  rows: RankRow[];
  sort: { col: number; dir: "asc" | "desc" };
  onSort: (col: number) => void;
}) {
  return (
    <table className="kb-ranktable">
      <thead>
        <tr>
          <th scope="col">모델</th>
          {COLUMNS.map((c, i) => (
            <th
              key={c}
              scope="col"
              aria-sort={sort.col === i ? (sort.dir === "asc" ? "ascending" : "descending") : undefined}
            >
              <button type="button" className="kb-sort" onClick={() => onSort(i)}>
                {c}
                <span className="kb-sort__glyph" aria-hidden="true" />
              </button>
            </th>
          ))}
        </tr>
      </thead>
      <tbody>
        {rows.map((r) => (
          <tr key={r.id}>
            <th scope="row">
              <span>
                <span className="kb-mine">{r.name}</span>
                {r.chip && <Chip tone={r.chip.tone}>{r.chip.text}</Chip>}
              </span>
            </th>
            {r.cells.map((c, i) => (
              <td key={i}>
                <div className={cellClass(c.rank, c.value)}>
                  {c.value === null ? (
                    <span>—</span>
                  ) : (
                    <>
                      {c.rank !== null && <span>{c.rank}위</span>}
                      <span>{c.value.toFixed(1)}%</span>
                    </>
                  )}
                </div>
              </td>
            ))}
          </tr>
        ))}
      </tbody>
    </table>
  );
}
