export const money = (n: number) => `$${n.toFixed(2)}`;
export const dollars = (cents: number) => money(cents / 100);
