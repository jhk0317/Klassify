/** A size as shown: rounded to 10 MB, "약 190MB". */
export function mb(bytes: number): string {
  return `약 ${Math.round(bytes / 1e6 / 10) * 10}MB`;
}
