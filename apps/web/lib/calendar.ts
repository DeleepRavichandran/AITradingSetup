// The API computes realised P&L in INR after both legs' charges. Only sum published daily amounts.
export type Session = { account: string; day: string; state: string; fill_count?: number | null };
export type ReviewIndex = { sessions: Session[]; holidays?: Record<string, string> };
export type Market = { ist_time: string; state: string; holiday_calendar: string };
type Review = {
  account?: string; day?: string; generated_at?: string; headline?: string[]; caution?: string;
  trade_report?: { day?: string; net_inr?: number; round_trips?: number; won?: number; lost?: number };
  loss_study?: { net_inr?: number; trades?: number; reconciliation?: {
    reconciled: boolean; ledger_net_inr?: number; ledger_round_trips?: number
  }};
  monte_carlo?: { trades?: number; net_pnl_inr?: number };
};
export type ReviewResponse = { account: string; day: string; review: Review | null };
export type Reading = { label: string; net: number | null; trips: number | null; won: number | null; lost: number | null;
  notes: string[]; generated?: string; caution?: string };
const empty = (label: string): Reading => ({ label, net: null, trips: null, won: null, lost: null, notes: [] });
const count = (n: unknown): n is number => typeof n === "number" && Number.isSafeInteger(n) && n >= 0;
const money = (n: unknown): n is number => typeof n === "number" && Number.isFinite(n);

export function readDay(session: Session, response: ReviewResponse): Reading {
  const r = response.review;
  if (response.account !== session.account || response.day !== session.day ||
      (r?.account != null && r.account !== session.account) || (r?.day != null && r.day !== session.day) ||
      (r?.trade_report?.day != null && r.trade_report.day !== session.day)) return empty("Session mismatch");
  const tr = r?.trade_report, study = r?.loss_study, rec = study?.reconciliation, mc = r?.monte_carlo;
  const result = { ...empty("Ledger unavailable"), notes: r?.headline ?? [], generated: r?.generated_at, caution: r?.caution };
  const totals = [rec?.ledger_net_inr, study?.net_inr, tr?.net_inr, mc?.net_pnl_inr].filter(money);
  const counts = [rec?.ledger_round_trips, study?.trades, tr?.round_trips, mc?.trades].filter(count);
  const trips = counts[0] ?? null, net = totals[0] ?? null;
  // daily_review.build omits an unreconciled study and leaves the reason in its saved headline.
  if (r?.headline?.some(line => line.startsWith("Not published: the study did not reconcile")) ||
      rec?.reconciled === false || counts.some(n => n !== trips) ||
      totals.some(n => Math.round(n * 100) !== Math.round(totals[0] * 100)) ||
      (trips === 0 && net != null && net !== 0) || (session.fill_count === 0 && (trips || net)) ||
      (count(tr?.won) && count(tr?.lost) && trips != null && tr.won + tr.lost > trips)) {
    return { ...result, notes: [], label: "Ledger conflict" };
  }
  if (session.fill_count === 0 || mc?.trades === 0) {
    return { ...result, label: session.fill_count === 0 ? "No trades" : "No exits", net: 0, trips: 0, won: 0, lost: 0 };
  }
  // A saved trade report is a day-scoped ledger read. A legacy loss study needs its explicit reconciliation.
  if (!tr && !rec?.reconciled && !money(mc?.net_pnl_inr)) return result;
  if (trips == null || net == null || (!trips && !count(tr?.round_trips) && !rec?.reconciled)) return result;
  return { ...result, label: !trips ? "No exits" : net > 0 ? "Win" : net < 0 ? "Loss" : "Flat",
    net, trips, won: count(tr?.won) ? tr.won : null, lost: count(tr?.lost) ? tr.lost : null };
}

export const monthTitle = (month: string) => new Date(month + "-01T12:00:00Z").toLocaleDateString("en-IN", { timeZone: "UTC", month: "long", year: "numeric" });
export function shiftMonth(month: string, offset: number) {
  const date = new Date(month + "-01T12:00:00Z");
  date.setUTCMonth(date.getUTCMonth() + offset);
  return date.toISOString().slice(0, 7);
}
export function monthWeeks(month: string): (string | null)[][] {
  const date = new Date(month + "-01T12:00:00Z");
  const cells: (string | null)[] = Array((date.getUTCDay() + 6) % 7).fill(null);
  while (date.toISOString().startsWith(month)) {
    cells.push(date.toISOString().slice(0, 10));
    date.setUTCDate(date.getUTCDate() + 1);
  }
  while (cells.length % 7) cells.push(null);
  return Array.from({ length: cells.length / 7 }, (_, i) => cells.slice(i * 7, i * 7 + 7));
}
export function unlistedDay(day: string, today: string, market?: Market, holidays?: Record<string, string>) {
  const weekday = new Date(day + "T12:00:00Z").getUTCDay();
  if (holidays && Object.hasOwn(holidays, day)) return "Holiday";
  if ([0, 6].includes(weekday)) return "Weekend";
  if (market?.ist_time.startsWith(day) && market.holiday_calendar === "supplied" && market.state === "closed (holiday or weekend)") return "Holiday";
  return day > today ? "Upcoming" : day === today ? "Awaiting close record" : "No record";
}
export function subtotal(days: Reading[]) {
  const available = days.filter(d => d.net !== null);
  return {
    net: available.length ? available.reduce((n, d) => n + Math.round(d.net! * 100), 0) / 100 : null,
    covered: available.length, traded: available.filter(d => d.trips != null && d.trips > 0).length,
    wins: available.filter(d => d.net! > 0).length, losses: available.filter(d => d.net! < 0).length,
  };
}
