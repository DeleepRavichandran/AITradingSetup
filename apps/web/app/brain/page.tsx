"use client";
/* Brain Intelligence (services/screening/brain.py, observation only). What the brain knows, what it doubts, where it was
   wrong and corrected itself, and how each of its abilities measures against a simple baseline. Data: /brain.
   No combined intelligence score, no confidence percentages, no simulated agent activity. */
import { useState } from "react";
import { Tag, signedPct, statusTone } from "@/components/vega";
import { useApi } from "@/lib/api";

const KTONE: Record<string, string> = { "observed fact": "info", "unverified hypothesis": "wait", "experimental finding": "ok", "validated finding": "ok",
  "contradicted finding": "no", "superseded finding": "", "invalidated finding": "no" };
const yn = (v: any) => (v === true ? "pass" : v === false ? "fail" : "unknown");

export default function Brain() {
  const q = useApi<any>("/brain", 120000);
  const desk = useApi<any>("/research/desk", 120000);
  const pm = useApi<any>("/premarket", 120000);
  const cs = useApi<any>("/research/concepts", 300000).data;
  const csRows = (cs?.results || []).filter((r: any) => r.horizon === 6);
  const d = q.data;
  const u = d?.uncertainty;
  const [knowledgeFilter, setKnowledgeFilter] = useState("");
  const entries = (d?.knowledge || []).filter((k: { status: string }) => !knowledgeFilter || k.status === knowledgeFilter);
  return (
    <>
      <div className="vhead"><div><h1>Brain Intelligence</h1><p>What the brain knows, what it doubts, and where it corrected itself. Observation only: it changes no trade.</p></div>
        {d?.account && <Tag tone="vio">{d.version} · {d.account}</Tag>}</div>
      {q.error && <div className="banner crit">Brain report unavailable: {q.error}</div>}
      {!d && !q.error && <p className="empty">Reading the ledgers…</p>}
      {d && !d.account && <div className="banner info">{d.note}</div>}
      {d?.account && <>
        <div className="vmetrics">
          <div className="vm"><div className="l">Entries checked</div><div className="n">{u.entries}</div><div className="f">gates evaluated at each decision minute</div></div>
          <div className="vm"><div className="l">Would have abstained</div><div className="n">{u.would_abstain}<small> of {u.entries}</small></div><div className="f">failed at least one mandatory gate</div></div>
          <div className="vm"><div className="l">Knowledge entries</div><div className="n">{d.knowledge.length}</div><div className="f">{d.corrections.length} self-correction{d.corrections.length === 1 ? "" : "s"}, history kept</div></div>
          <div className="vm"><div className="l">Data quality</div><div className="n">{d.data_quality.quarantined}<small> quarantined</small></div><div className="f">{d.data_quality.conflicts} conflicting · {d.data_quality.late} late bars</div></div>
        </div>

        <div className="grid g2">
          <section className="vp" aria-labelledby="un-h">
            <div className="h"><div><h2 id="un-h">Uncertainty gates</h2><div className="sub2">{u.note}</div></div></div>
            <div className="b">
              {d.gates_now?.length > 0 && <><h3 style={{ marginTop: 0 }}>Right now</h3><ul className="gates" data-testid="gates-now">{d.gates_now.map((g: any) =>
                <li key={g.gate}><i style={{ background: g.ok ? "var(--good)" : g.ok === false ? "var(--crit)" : "var(--muted)" }} />{g.gate}<span className="r">{g.detail}</span></li>)}</ul></>}
              <h3>At past decisions</h3>
              <div className="tw"><table data-testid="gate-summary"><thead><tr><th>Gate</th><th className="r">Pass</th><th className="r">Fail</th><th className="r">Unknown</th></tr></thead>
                <tbody>{Object.entries(u.by_gate).map(([k, v]: any) => <tr key={k}><td>{{ fresh: "Data fresh", complete: "Data complete", evidence: "Positive expected edge after costs", familiar: "Familiar market conditions" }[k as string] || k}</td>
                  <td className="r">{v.pass}</td><td className="r">{v.fail}</td><td className="r">{v.unknown}</td></tr>)}</tbody></table></div>
              <p className="dim" style={{ fontSize: 12, margin: "8px 0 0" }}>{u.with_contradiction} entries had contradicting chart evidence at the time. "Unknown" is never counted as a pass.</p>
            </div>
          </section>
          <section className="vp" aria-labelledby="dq-h">
            <div className="h"><div><h2 id="dq-h">Decision quality versus outcome</h2><div className="sub2">{d.quality.note}</div></div></div>
            <div className="b vlist" data-testid="quality-matrix">{Object.entries(d.quality.matrix).map(([k, v]: any) => <div key={k}><span>{k}</span><b>{v}</b></div>)}
              {!Object.keys(d.quality.matrix).length && <div><span>No completed trade yet</span><b>—</b></div>}</div>
          </section>
        </div>

        <section className="vp" style={{ marginTop: 14 }} aria-labelledby="kn-h">
          <div className="h"><div><h2 id="kn-h">Knowledge</h2><div className="sub2">Versioned on the evidence ledger; a correction is a new version, never a deletion</div></div></div>
          <div className="b"><label>Evidence status<select value={knowledgeFilter} onChange={e => setKnowledgeFilter(e.target.value)}>
            <option value="">All statuses</option>{Object.keys(KTONE).map(s => <option key={s}>{s}</option>)}</select></label>
            <span role="status" className="dim">{entries.length} of {d.knowledge.length} entries</span></div>
          <div className="tw" style={{ ["--mh" as any]: "420px" }} tabIndex={0} aria-label="Knowledge entries (scrollable)"><table className="wrap" data-testid="knowledge">
            <thead><tr><th>Id</th><th>Status</th><th>Statement</th><th>Evidence</th><th>Limitations</th></tr></thead>
            <tbody>{entries.map((k: any) => <tr key={k.id}><td><b>{k.id}</b><span className="st">v{k.version} · {String(k.at).slice(0, 10)}</span></td>
              <td><Tag tone={KTONE[k.status] ?? ""}>{k.status}</Tag></td><td style={{ minWidth: 260 }}>{k.statement}
                {k.contradicting?.length > 0 && <span className="st">contradicted by: {k.contradicting.slice(0, 2).join("; ")}</span>}</td>
              <td style={{ fontSize: 12 }}>{Object.entries(k.evidence || {}).filter(([, v]) => v != null).map(([a, b]) => `${a} ${typeof b === "number" ? Math.round((b as number) * 1e4) / 1e4 : b}`).join(" · ") || "—"}</td>
              <td style={{ fontSize: 12, minWidth: 180 }} className="ink2">{k.limitations || "—"}</td></tr>)}</tbody>
          </table></div>
          {d.corrections.length > 0 && <div className="ft"><span>Corrections: {d.corrections.map((c: any) => `${c.id} ${c.from} → ${c.to}`).join("; ")}</span></div>}
        </section>

        <div className="grid g2" style={{ marginTop: 14 }}>
          <section className="vp" aria-labelledby="sh-h">
            <div className="h"><div><h2 id="sh-h">Counterfactual shadow outcomes</h2><div className="sub2">{d.shadow.kind}</div></div></div>
            {d.shadow.alternatives?.length ? <div className="tw"><table data-testid="shadow"><thead><tr><th>Alternative (fixed in advance)</th><th className="r">Mean per rupee</th><th className="r">Trades</th></tr></thead>
              <tbody>{d.shadow.alternatives.map((a: any) => <tr key={a.alternative}><td>{a.alternative}</td><td className="r"><span className={a.mean_ret >= 0 ? "up" : "down"}>{signedPct(a.mean_ret, 3)}</span></td><td className="r">{a.n}</td></tr>)}</tbody></table></div>
              : <p className="empty">No completed trade yet.</p>}
            <div className="ft"><span>{d.shadow.limitations}</span></div>
          </section>
          <section className="vp" aria-labelledby="dc-h">
            <div className="h"><div><h2 id="dc-h">Strategy decay and shared risk</h2><div className="sub2">Page-Hinkley per strategy type; correlated strategies count as one bet</div></div></div>
            <div className="tw" style={{ ["--mh" as any]: "260px" }} tabIndex={0} aria-label="Strategy decay by type (scrollable)"><table data-testid="decay"><thead><tr><th>Strategy type</th><th className="r">Trades</th><th className="r">1st half</th><th className="r">2nd half</th><th>Deterioration</th></tr></thead>
              <tbody>{d.decay.map((x: any) => <tr key={x.strategy_type}><td>{x.strategy_type}</td><td className="r">{x.round_trips}</td><td className="r">{signedPct(x.first_half_mean, 3)}</td>
                <td className="r">{signedPct(x.second_half_mean, 3)}</td><td>{x.deterioration === "alarm" ? <Tag tone="no">alarm</Tag> : x.deterioration}</td></tr>)}</tbody></table></div>
            <div className="ft"><span>At most {d.shared_risk.max_concurrent} positions open together · {d.shared_risk.same_stock_same_day_by_several_strategies} stock-days traded by several strategies · {d.shared_risk.highly_correlated_types?.length || 0} highly correlated pairs</span></div>
          </section>
        </div>

        <section className="vp" style={{ marginTop: 14 }} aria-labelledby="ms-h">
          <div className="h"><div><h2 id="ms-h">Measuring the brain itself</h2><div className="sub2">{d.principles}</div></div></div>
          <div className="tw" style={{ ["--mh" as any]: "none" }}><table className="wrap" data-testid="brain-metrics"><thead><tr><th>Measure</th><th>Now</th><th>Reference baseline</th><th>Evidence</th></tr></thead>
            <tbody>{d.metrics.map((m: any) => <tr key={m.measure}><td><b>{m.measure}</b></td><td>{m.value}</td><td className="ink2">{m.baseline}</td><td className="dim">{m.evidence}</td></tr>)}</tbody></table></div>
        </section>

        <section className="vp" style={{ marginTop: 14 }} aria-labelledby="cs-h">
          <div className="h"><div><h2 id="cs-h">Market-structure concepts on trial</h2><div className="sub2">Development selects (session-clustered, corrected against zero, a simpler rule and random timing); the sealed holdout is read once, only for survivors. 6 candles ahead; means are development</div></div>
            {cs?.run && <Tag tone="vio">run {cs.run}</Tag>}</div>
          {csRows.length ? <div className="tw" style={{ ["--mh" as any]: "420px" }} tabIndex={0} aria-label="Concept study results (scrollable)"><table data-testid="concepts">
            <thead><tr><th>Concept</th><th>Source</th><th className="r">Events</th><th className="r">Mean after costs</th><th className="r">Simpler rule</th><th className="r">Random timing</th><th className="r">Holdout</th><th>Status</th></tr></thead>
            <tbody>{csRows.map((r: any) => <tr key={`${r.source}-${r.concept}`}><td><b>{r.concept.replace(/_/g, " ")}</b><span className="st">{r.family}</span></td><td className="dim">{r.source}</td>
              <td className="r">{r.n}</td><td className="r">{signedPct(r.mean_net, 3)}</td><td className="r">{r.baseline ? signedPct(r.baseline_mean, 3) : "—"}</td>
              <td className="r">{signedPct(r.placebo_mean, 3)}</td><td className="r">{signedPct(r.holdout_mean, 3)}</td>
              <td><Tag tone={statusTone(r.verdict)}>{r.verdict}</Tag>{r.reason && <span className="st" style={{ maxWidth: 260, whiteSpace: "normal" }}>{r.reason}</span>}</td></tr>)}</tbody>
          </table></div> : <p className="empty">No concept study yet: it runs with each daily review.</p>}
          <div className="ft"><span>Candle patterns are inferences, not evidence of institutional orders. Not available: {(cs?.unavailable || []).slice(0, 4).join(", ")}.</span></div>
        </section>

        <section className="vp" style={{ marginTop: 14 }} aria-labelledby="sb-h">
          <div className="h"><div><h2 id="sb-h">Forward test: shadow portfolio B vs the incumbent</h2><div className="sub2">Prospective, uncertainty-aware paper portfolio fed the same bars; hypothetical, never account performance</div></div>
            {d.shadow_B && <Tag tone={d.shadow_B.reading.startsWith("ahead") ? "ok" : d.shadow_B.reading.startsWith("behind") ? "no" : "wait"} testid="shadow-b">{d.shadow_B.reading}</Tag>}</div>
          {d.shadow_B ? <div className="b vlist">
            <div><span>Sessions compared (since {String(d.shadow_B.since).slice(0, 10)})</span><b>{d.shadow_B.sessions}</b></div>
            <div><span>Mean daily difference B - A [95%]</span><b>{signedPct(d.shadow_B.mean_daily_difference, 3)} [{signedPct(d.shadow_B.ci[0], 3)}, {signedPct(d.shadow_B.ci[1], 3)}]</b></div>
            <div><span>Round trips B / A</span><b>{d.shadow_B.quality_B.round_trips ?? 0} / {d.shadow_B.quality_A.round_trips ?? 0}</b></div>
          </div> : <p className="empty">Shadow portfolio B starts with the live bot after the next update.</p>}
          {d.shadow_B && <div className="ft"><span>{d.shadow_B.note}</span></div>}
        </section>

        <div className="grid g2" style={{ marginTop: 14 }}>
          <section className="vp" aria-labelledby="rq-h">
            <div className="h"><div><h2 id="rq-h">Research questions</h2><div className="sub2">Raised by the brain from recorded evidence, ranked by expected benefit (bps of capital per session, if true) x probability true / sessions needed; rejected ones stay closed without new evidence</div></div></div>
            {d.research_questions?.length ? <ul className="list" data-testid="research-questions" style={{ padding: "0 16px 12px" }}>{d.research_questions.slice(0, 8).map((q: any) =>
              <li key={q.id}><div className="t"><b>{q.question}</b>{q.reopened && <Tag tone="wait">reopened: {q.reopened}</Tag>}</div>
                <div className="d">Evidence: {q.evidence.join("; ") || "—"}{q.contradicting?.length ? ` · Against: ${q.contradicting.join("; ")}` : ""}</div>
                <div className="d">Falsified if {q.falsification}. Experiment: {q.experiment}.</div>
                {q.benefit_bps_per_session != null && <div className="d dim">Priority {q.priority}: {q.benefit_measured ? `${q.benefit_bps_per_session} bps/session if true` : "benefit not measured (1 bp default)"} x P(true) {q.p_true} / {q.sessions_to_decide} sessions</div>}</li>)}</ul>
              : <p className="empty">No open research question from the current evidence.</p>}
          </section>
          <section className="vp" aria-labelledby="rc-h">
            <div className="h"><div><h2 id="rc-h">Adaptation recommendations</h2><div className="sub2">Never a switch by itself; changes need validation and your approval</div></div></div>
            <div className="b"><ul className="gates" data-testid="recommendations">{(d.recommendations || []).map((r: any) => <li key={r.methodology}>
              <i style={{ background: r.action === "continue" ? "var(--good)" : r.action === "suspend" || r.action === "roll back" ? "var(--crit)" : "var(--warn)" }} />
              <span><b>{r.methodology}</b>: {r.action}<span className="st">{r.why}</span></span></li>)}</ul></div>
          </section>
        </div>

        <section className="vp" style={{ marginTop: 14 }} aria-labelledby="pm-h">
          <div className="h"><div><h2 id="pm-h">Pre-market shadow selection</h2><div className="sub2">Chosen before 09:15 from data known at the previous close; never traded; judged against the rest and a random pick</div></div>
            {pm.data?.selected_vs_random?.reading && <Tag tone={pm.data.selected_vs_random.reading.startsWith("ahead") ? "ok" : pm.data.selected_vs_random.reading.startsWith("behind") ? "no" : "wait"} testid="pm-reading">vs random: {pm.data.selected_vs_random.reading}</Tag>}</div>
          {pm.data?.latest ? <div className="b vlist" data-testid="premarket">
            <div><span>{pm.data.latest.day} (chosen {String(pm.data.latest.decided_at).slice(11, 16)}{pm.data.latest.late ? ", after the open: not evidence" : ""})</span><b>{pm.data.latest.selected.join(", ")}</b></div>
            <div><span>Random pick of the same size</span><b>{pm.data.latest.placebo.join(", ")}</b></div>
            <div><span>Sessions evaluated (on time)</span><b>{pm.data.sessions_evaluated} of {pm.data.min_sessions} needed</b></div>
            <div><span>Bot net per trade: selected / other stocks</span><b>{pm.data.bot.net_per_trade_selected == null ? "—" : `₹${pm.data.bot.net_per_trade_selected.toFixed(0)}`} / {pm.data.bot.net_per_trade_others == null ? "—" : `₹${pm.data.bot.net_per_trade_others.toFixed(0)}`}</b></div>
          </div> : <p className="empty">The first selection is made before tomorrow's open (09:00-09:14).</p>}
          <div className="ft"><span>{pm.data?.note || "shadow only: the bot's trading is unchanged"}</span></div>
        </section>

        <section className="vp" style={{ marginTop: 14 }} aria-labelledby="dk-h">
          <div className="h"><div><h2 id="dk-h">Research desk: methodologies found and tested</h2><div className="sub2">Discovered in open research (arXiv, OpenAlex) or supplied by you; a claim is never evidence; incomplete rules are not filled in</div></div>
            {desk.data && <Tag tone="" testid="desk-counts">{desk.data.report.sources} sources · {desk.data.report.cards} cards</Tag>}</div>
          {desk.data?.cards?.length ? <div className="tw" tabIndex={0} aria-label="Research desk cards (scrollable)" style={{ ["--mh" as any]: "420px" }}><table data-testid="desk-cards">
            <thead><tr><th>Methodology</th><th>Source</th><th>Rule (as stated)</th><th>Status</th></tr></thead>
            <tbody>{desk.data.cards.filter((c: any) => c.research_status !== "incomplete").concat(desk.data.cards.filter((c: any) => c.research_status === "incomplete").slice(0, 6)).map((c: any) =>
              <tr key={c.id}><td><b>{c.mechanism}</b>{c.interpreted?.length ? <div className="dim" style={{ fontSize: 12 }}>interpreted: {c.interpreted.join("; ")}</div> : null}
                {c.missing?.length ? <div className="dim" style={{ fontSize: 12 }}>missing: {c.missing.join("; ")}</div> : null}</td>
                <td>{c.source.url ? <a href={c.source.url} target="_blank" rel="noreferrer noopener">{c.source.title}</a> : c.source.title}<div className="dim" style={{ fontSize: 12 }}>{c.source.provider}{c.source.published ? `, ${c.source.published}` : ""}</div></td>
                <td style={{ fontSize: 12 }}>{c.source_rule}</td>
                <td><Tag tone={c.research_status.startsWith("rejected") ? "no" : c.research_status.startsWith("paper") ? "ok" : "wait"}>{c.research_status}</Tag>
                  {c.synthetic_data ? <div className="dim" style={{ fontSize: 12 }}>tested on synthetic data only</div> : null}</td></tr>)}</tbody></table></div>
            : <p className="empty">The research desk has not run yet. On the laptop, outside market hours: research-desk.</p>}
        </section>

        <section className="vp" style={{ marginTop: 14 }} aria-labelledby="ni-h">
          <div className="h"><div><h2 id="ni-h">Not built yet</h2><div className="sub2">Stated plainly so no page implies more than exists</div></div></div>
          <div className="b"><ul className="list" data-testid="not-implemented">{d.not_implemented.map((x: string) => <li key={x} className="t" style={{ fontSize: 13 }}>{x}</li>)}</ul></div>
        </section>
        <p className="dim" style={{ fontSize: 12, marginTop: 14 }}>Generated {String(d.generated_at).replace("T", " ")}. Shadow outcomes and gate splits use later prices and are research records only; no trading decision reads them.</p>
      </>}
    </>
  );
}
