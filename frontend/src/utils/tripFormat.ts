export function formatRange(start: string | null, end: string | null): string {
  if (!start) return "Unknown dates";
  const s = new Date(start);
  const e = end ? new Date(end) : s;
  const opts: Intl.DateTimeFormatOptions = { day: "numeric", month: "short", year: "numeric" };
  if (s.toDateString() === e.toDateString()) return s.toLocaleDateString(undefined, opts);
  return `${s.toLocaleDateString(undefined, { day: "numeric", month: "short" })} – ${e.toLocaleDateString(undefined, opts)}`;
}

export function nightsBetween(start: string | null, end: string | null): number {
  if (!start || !end) return 0;
  const s = new Date(start);
  s.setHours(0, 0, 0, 0);
  const e = new Date(end);
  e.setHours(0, 0, 0, 0);
  return Math.round((e.getTime() - s.getTime()) / 86_400_000);
}
