"use client";
import Link from "next/link";
import { useEffect, useMemo, useState } from "react";
import { api, inr, useApi } from "@/lib/api";
import { monthTitle, monthWeeks, readDay, shiftMonth, subtotal, unlistedDay } from "@/lib/calendar";
import type { Market, Reading, ReviewIndex, ReviewResponse, Session } from "@/lib/calendar";
import css from "./calendar.module.css";

const weekdays = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const tone = (n: number | null) => n == null || n === 0 ? "" : n > 0 ? "up" : "down";
const dateLabel = (d: string) => new Date(d + "T12:00:00Z").toLocaleDateString("en-IN", { weekday: "long", day: "numeric", month: "long", year: "numeric", timeZone: "UTC" });

function Month({ account, month, sessions, today, market, holidays }: { account: string; month: string; sessions: Session[];
  today: string; market?: Market; holidays?: Record<string, string> }) {
  const listed = useMemo(() => sessions.filter(s => s.account === account && s.day.startsWith(month + "-")), [sessions, account, month]);
  const [pick, setPick] = useState(() => listed[0]?.day || (today.startsWith(month) ? today : month + "-01"));
  const [readings, setReadings] = useState<Record<string, Reading>>({});
  const [failures, setFailures] = useState<Record<string, string>>({});
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setFailures({}); setReadings({});
    let next = 0;
    async function load() {
      while (!controller.signal.aborted && next < listed.length) {
        const s = listed[next++];
        try {
          const reply = await api<ReviewResponse>(`/review/${encodeURIComponent(account)}/${s.day}`, { signal: controller.signal });
          const reading = readDay(s, reply);
          if (!controller.signal.aborted) setReadings(prev => ({ ...prev, [s.day]: reading }));
        } catch (error) {
          if (!controller.signal.aborted) setFailures(prev => ({ ...prev, [s.day]: error instanceof Error ? error.message : "Request failed" }));
        }
      }
    }
    // Review documents include full trade journals. Limit pressure on the paper server.
    for (let i = 0; i < Math.min(3, listed.length); i++) void load();
    return () => controller.abort();
  }, [listed, account, attempt]);
  const weeks = monthWeeks(month);
  const records = new Map(listed.map(s => [s.day, s]));
  const label = (d: string) => readings[d]?.label ?? (failures[d] ? "Read failed" : records.has(d) ? "Loading…" : unlistedDay(d, today, market, holidays));
  const sum = subtotal(Object.values(readings)), selected = readings[pick], session = records.get(pick);
  const unresolved = weeks.flat().filter((d): d is string => !!d && d <= today && (records.has(d) ? readings[d]?.net == null : ["No record", "Awaiting close record"].includes(label(d)))).length;
  const detailHref = "/review?" + new URLSearchParams({ account, day: pick }).toString();
  return <>
    <div className={css.metrics}>
      <div><span>Month · recorded net</span><strong className={tone(sum.net)}>{inr(sum.net, 2)}</strong></div>
      <div><span>Days with exits</span><strong>{sum.covered ? sum.traded : "—"}</strong></div>
      <div><span>Winning days</span><strong>{sum.covered ? sum.wins : "—"}</strong></div>
      <div><span>Losing days</span><strong>{sum.covered ? sum.losses : "—"}</strong></div>
    </div>
    <p className={css.coverage} role="status">Ledger coverage · {sum.covered} of {listed.length} closed sessions. {unresolved > 0 && `Figures unavailable for ${unresolved} past or current date${unresolved === 1 ? "" : "s"}. Totals include recorded days only.`}</p>
    <div className={css.layout}>
      <section className={css.panel} aria-label={monthTitle(month)}>
        <div className={css.weekdays}>{weekdays.map(d => <span key={d}>{d}</span>)}</div>
        {weeks.map((week, i) => {
          const dates = week.filter((d): d is string => !!d);
          const w = subtotal(dates.flatMap(d => readings[d] ? [readings[d]] : []));
          return <div key={dates[0]}>
            <div className={css.week}>{week.map((day, j) => {
              if (!day) return <span key={j} className={css.blank} />;
              const value = readings[day]?.net ?? null;
              return <button key={day} type="button" onClick={() => {
                setPick(day);
                if (window.matchMedia("(max-width: 990px)").matches) document.getElementById("calendar-detail")?.focus();
              }} className={css.cell}
                aria-pressed={pick === day} aria-label={`${dateLabel(day)}, ${label(day)}${value == null ? "" : ", " + inr(value, 2)}`}
                data-state={label(day)} title={label(day)}>
                <span>{Number(day.slice(-2))}</span><b className={tone(value)}>{value == null ? <><span className={css.fullLabel}>{label(day)}</span><span className={css.shortLabel}>{label(day) === "Weekend" ? "Wknd" : label(day) === "No record" ? "Missing" : label(day)}</span></> : inr(value, 2)}</b>
                {value != null && <small>{label(day)}</small>}
              </button>;
            })}</div>
            <div className={css.weekTotal}><span>Week {i + 1} · {Number(dates[0].slice(-2))}–{Number(dates.at(-1)!.slice(-2))}</span>
              <span>{w.covered} recorded · <b className={tone(w.net)}>{inr(w.net, 2)}</b></span></div>
          </div>;
        })}
      </section>
      <section id="calendar-detail" tabIndex={-1} className={css.detail} aria-label="Selected session" aria-live="polite">
        <p className={css.kicker}>Session journal</p><h2>{dateLabel(pick)}</h2>
        <p className={css.status}>{label(pick)}{session && ` · Review ${session.state}`}</p>
        {session ? <>
          <dl>{[["After-cost realised P&L", inr(selected?.net, 2)], ["Closed trades", selected?.trips ?? "—"],
            ["Winning / losing trades", `${selected?.won ?? "—"} / ${selected?.lost ?? "—"}`]].map(([k, v]) => <div key={k}><dt>{k}</dt><dd>{v}</dd></div>)}</dl>
          {failures[pick] && <p role="alert">Could not read this session. {failures[pick]}</p>}
          {selected?.notes.length ? <><h3>Saved findings</h3><ul>{selected.notes.slice(0, 3).map((n, i) => <li key={i}>{n}</li>)}</ul></> :
            <p>{selected ? "No saved findings for this session." : "Findings appear when the review is available."}</p>}
          {selected?.generated && <p className={css.coverage}>Review saved {selected.generated.replace("T", " ")}</p>}
          {selected?.caution && <p className={css.coverage}>{selected.caution}</p>}
          <Link href={detailHref}>Open full daily review →</Link>
        </> : <p>{label(pick) === "Holiday" ? holidays?.[pick] || "The exchange calendar confirms a holiday." :
          label(pick) === "Weekend" ? "No closed session is listed for this weekend date." :
          label(pick) === "Upcoming" ? "This session date is in the future." : "The review index has no closed session for this account and date. Trading activity is unknown."}</p>}
      </section>
    </div>
    {Object.keys(failures).length > 0 && <button type="button" onClick={() => setAttempt(x => x + 1)}>Retry session reads</button>}
  </>;
}

export default function Calendar() {
  const index = useApi<ReviewIndex>("/review");
  const status = useApi<{ market: Market }>("/platform/status");
  const [accountChoice, chooseAccount] = useState("");
  const [monthChoice, chooseMonth] = useState("");
  const sessions = index.data?.sessions;
  const today = status.data?.market?.ist_time.slice(0, 10) ?? new Date().toLocaleDateString("en-CA", { timeZone: "Asia/Kolkata" });
  const accounts = Array.from(new Set(sessions?.map(s => s.account)));
  const account = accounts.includes(accountChoice) ? accountChoice : accounts[0] || "";
  const month = monthChoice || sessions?.find(s => s.account === account)?.day.slice(0, 7) || today.slice(0, 7);
  return <>
    <div className="vhead"><div><h1>Performance &amp; Learning Calendar</h1>
      <p>Realised paper P&amp;L by exit date, after both legs’ charges. All dates are in IST.</p></div></div>
    {index.error ? <div role="alert" className="banner crit">Session index unavailable. {index.error} <button onClick={index.reload}>Retry</button></div> :
      !sessions ? <p role="status">Reading the session index…</p> : <>
      <div className={css.toolbar}><h2>{monthTitle(month)}</h2><div>
        {accounts.length > 0 && <label>Paper account<select value={account} onChange={e => { chooseAccount(e.target.value); chooseMonth(""); }}>
          {accounts.map(a => <option key={a}>{a}</option>)}</select></label>}
        <button aria-label="Previous month" onClick={() => chooseMonth(shiftMonth(month, -1))}>←</button>
        <label>Month<input type="month" value={month} onChange={e => { if (/^[1-9]\d{3}-(0[1-9]|1[0-2])$/.test(e.target.value)) chooseMonth(e.target.value); }} /></label>
        <button aria-label="Next month" onClick={() => chooseMonth(shiftMonth(month, 1))}>→</button>
        <button onClick={index.reload}>Refresh</button>
      </div></div>
      {!sessions.length && <p className="banner info">The paper ledger has no indexed closed sessions yet.</p>}
      <Month key={JSON.stringify([account, month])} account={account} month={month} sessions={sessions} today={today} market={status.data?.market} holidays={index.data?.holidays} />
    </>}
  </>;
}
