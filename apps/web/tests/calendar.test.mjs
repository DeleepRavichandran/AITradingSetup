import assert from "node:assert/strict";
import test from "node:test";
import { monthWeeks, readDay, shiftMonth, subtotal, unlistedDay } from "../lib/calendar.ts";
const s = { account: "paper-a", day: "2024-02-29", state: "done" };
const day = (review, session = s) => readDay(session, { ...s, review });
const report = (net, won, lost) => ({ trade_report: { day: s.day, net_inr: net, round_trips: won + lost, won, lost } });

test("monthly and in-month weekly sums use paise and omit missing results", () => {
  const rows = [day(report(12.34, 2, 1)), day(report(-12.33, 1, 1)), day(null)];
  assert.deepEqual(subtotal(rows), { net: .01, covered: 2, traded: 2, wins: 1, losses: 1 });
  assert.equal(subtotal([day(null)]).net, null);
  assert.equal(day(report(0, 1, 1)).label, "Flat");
});
test("separate empty, confirmed no fills, no exits and legacy reconciled records", () => {
  assert.equal(day(null).net, null);
  assert.equal(day(null, { ...s, fill_count: 0 }).label, "No trades");
  assert.equal(day({ monte_carlo: { trades: 0 } }).label, "No exits");
  const legacy = day({ loss_study: { trades: 4, reconciliation: { reconciled: true, ledger_net_inr: -2.31, ledger_round_trips: 4 } } });
  assert.equal(legacy.net, -2.31);
  assert.equal(legacy.won, null);
  assert.equal(day({ loss_study: { net_inr: 23, trades: 2 } }).net, null);
  assert.equal(day({ trade_report: { net_inr: null, round_trips: 2 } }).net, null);
});
test("reject cross-account, cross-date and conflicting accounting evidence", () => {
  assert.equal(day({ ...report(45, 1, 0), account: "another" }).label, "Session mismatch");
  assert.equal(day({ ...report(45, 1, 0), day: "2024-03-01" }).net, null);
  assert.equal(day({ ...report(45, 1, 0), monte_carlo: { trades: 2 } }).net, null);
  assert.equal(day({ ...report(45, 1, 0), loss_study: { reconciliation: { reconciled: false } } }).net, null);
  assert.equal(day({ ...report(45, 1, 0), loss_study: { reconciliation: { reconciled: true, ledger_net_inr: 44.99 } } }).net, null);
});
test("ISO dates follow Monday weeks, leap days and year boundaries", () => {
  assert.equal(shiftMonth("2026-01", -1), "2025-12");
  assert.equal(monthWeeks("2024-02").flat().filter(Boolean).length, 29);
  assert.equal(monthWeeks("2026-11").length, 6);
  assert.equal(monthWeeks("2026-11")[0][6], "2026-11-01");
});
test("a missing weekday is only a holiday with dated exchange evidence", () => {
  const market = { holiday_calendar: "supplied", state: "closed (holiday or weekend)", ist_time: "2026-11-24 16:00" };
  assert.equal(unlistedDay("2026-11-23", "2026-11-24", market), "No record");
  assert.equal(unlistedDay("2026-11-24", "2026-11-24", market), "Holiday");
  assert.equal(unlistedDay("2026-11-24", "2026-11-24", { ...market, holiday_calendar: "not supplied (weekends only)" }), "Awaiting close record");
  assert.equal(unlistedDay("2026-11-22", "2026-11-24", market), "Weekend");
  assert.equal(unlistedDay("2026-11-25", "2026-11-24", market), "Upcoming");
});
