/** The model calls a run's median is spread over. */
export const CALLS_PER_RUN = 4;

const round2 = (n: number) => Math.round(n * 100) / 100;

/** The GPU time and cost of `runs` runs, from the median seconds of the last full probe. Null when no probe measured it. */
export function estimate({ median_seconds, runs, cents_per_hour }: { median_seconds: number | null; runs: number; cents_per_hour: number }):
  { hours: number; dollars: number } | null {
  if (median_seconds === null) return null;
  const hours = round2((median_seconds * runs * CALLS_PER_RUN) / 4 / 3600);
  return { hours, dollars: round2((hours * cents_per_hour) / 100) };
}
