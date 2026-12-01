"use client";
import { useEffect, useState } from "react";
import { Badge, Banner, Card, DataTable, Err, Issues, KV, Loading, Page, Stat } from "@/components/ui";
import { num, short, useApi } from "@/lib/api";

export default function Data() {
  const dss = useApi<any[]>("/datasets");
  const [pick, setPick] = useState<string | null>(null);
  useEffect(() => { const d0 = new URLSearchParams(window.location.search).get("dataset"); if (d0) setPick(d0); }, []);
  const [kind, setKind] = useState("EQ");
  const id = pick || dss.data?.[0]?.dataset_id || null;
  const d = dss.data?.find((x) => x.dataset_id === id);
  const det = useApi<any>(id ? `/datasets/${id}` : null);
  const q = useApi<any>(id ? `/datasets/${id}/quality?kind=${kind}` : null);
  const ev = useApi<any>("/events");
  return (
    <Page title="Data Quality" sub="Every dataset is immutable and content-hashed. Results link back to the exact hash shown here. Quality problems are reported, never silently repaired.">
      <Err e={dss.error} /><Loading on={dss.loading} />
      {q.data && <Issues testid="data-issues" items={[
        ...(q.data.integrity_failures || []).map((f: any) => ({ issue: `Integrity check failed: ${typeof f === "string" ? f : JSON.stringify(f)}`, affects: `every result built on ${id}`, tone: "crit" as const })),
        ...(q.data.issues || []).filter((x: any) => x.severity === "error").slice(0, 8).map((x: any) => ({ issue: `${x.symbol}: ${x.check} (${x.count}) ${x.detail || ""}`, affects: `backtests and research on ${id} (${x.symbol})`, tone: "crit" as const })),
        ...(q.data.issues || []).filter((x: any) => x.severity === "warning").slice(0, 6).map((x: any) => ({ issue: `${x.symbol}: ${x.check} (${x.count})`, affects: `${x.symbol} results on ${id}` })),
      ]} />}
      <Observatory />
      <Card title="Datasets"><DataTable onRow={(r) => setPick(r.dataset_id)} selected={(r) => r.dataset_id === id} maxHeight={220} cols={[
        { key: "dataset_id", label: "id" }, { key: "synthetic", label: "kind", f: (r) => <Badge s={r.synthetic ? "synthetic" : "real"} tone={r.synthetic ? "warn" : "good"} /> },
        { key: "source" }, { key: "licence" }, { key: "instruments", r: true }, { key: "intervals", f: (r) => r.intervals.join(", ") },
        { key: "content_hash", label: "content hash", f: (r) => <span className="mono">{short(r.content_hash, 16)}</span> }]} rows={dss.data} empty="No datasets. Run `nseql fixtures` or import data." /></Card>
      {d && det.data && <div className="grid g2" style={{ marginTop: 14 }}>
        <Card title="Provenance">
          <KV items={[["description", d.description], ["source", d.source], ["licence", d.licence], ["redistribution", d.redistribution_allowed ? "allowed" : "not allowed"],
            ["instruments by kind", Object.entries(d.kinds).map(([k, v]) => `${k} ${v}`).join(" · ")],
            ["range", Object.entries(d.range).map(([k, v]: any) => `${k}: ${String(v?.[0]).slice(0, 10)} → ${String(v?.[1]).slice(0, 10)}`).join(" · ")]]} />
          <details style={{ marginTop: 8 }}><summary>Technical: hashes, source files, ingest corrections ({d.audit_entries})</summary>
            <KV items={[["raw source files", d.raw_files], ["ingest corrections", d.audit_entries], ["content hash", <span key="h" className="mono" style={{ wordBreak: "break-all" }}>{d.content_hash}</span>]]} />
            {det.data.manifest.audit.length > 0 && <pre>{JSON.stringify(det.data.manifest.audit.slice(0, 20), null, 1)}</pre>}
          </details>
        </Card>
        <Card title="Research partition (fixed on first use)">
          {det.data.partition ? <KV items={[["development", `${det.data.partition.dev_start} → ${det.data.partition.dev_end}`], ["validation", `${det.data.partition.val_start} → ${det.data.partition.val_end}`],
            ["sealed", `${det.data.partition.sealed_start} → ${det.data.partition.sealed_end}`]]} /> : <div className="empty">No bars.</div>}
          <p className="dim" style={{ marginTop: 8 }}>Hypotheses are generated and tuned on development data, checked once on validation, and finalists get a single evaluation on the sealed window.</p>
          <h3>Corporate actions</h3>
          <DataTable maxHeight={170} cols={[{ key: "ex_date", label: "ex-date" }, { key: "symbol" }, { key: "kind" }, { key: "ratio", r: true }, { key: "amount", r: true }]} rows={det.data.corporate_actions} empty="None recorded." />
        </Card>
      </div>}
      {q.data && <div style={{ marginTop: 14 }}><Card title="Quality report" right={<select aria-label="Instrument kind" value={kind} onChange={(e) => setKind(e.target.value)}>{["EQ", "INDEX", "FUT", "OPT", "ALL"].map((k) => <option key={k}>{k}</option>)}</select>}>
        {q.data.integrity_failures.length > 0 && <Banner tone="crit">Integrity check FAILED for {q.data.integrity_failures.length} file(s): stored bytes no longer match the manifest.</Banner>}
        <div className="stats" style={{ marginBottom: 10 }}>
          <Stat k="Symbols checked" v={`${q.data.symbols_checked}/${q.data.symbols_total}`} h={q.data.truncated ? "truncated" : ""} />
          <Stat k="Sessions" v={q.data.sessions} h={`${q.data.first_session} → ${q.data.last_session}`} />
          <Stat k="Errors" v={q.data.issue_counts.error} tone={q.data.issue_counts.error ? "down" : undefined} /><Stat k="Warnings" v={q.data.issue_counts.warning} /><Stat k="Info" v={q.data.issue_counts.info} />
          <Stat k="Integrity" v={q.data.integrity_failures.length ? "FAILED" : "verified"} h="hash of every file" />
        </div>
        <p className="dim">Calendar: {q.data.calendar_source}</p>
        <div className="grid g2">
          <div><h3>Issues</h3><DataTable wrap maxHeight={300} cols={[{ key: "severity", f: (r) => <Badge s={r.severity} tone={r.severity === "error" ? "crit" : r.severity === "warning" ? "warn" : "info"} /> }, { key: "symbol" }, { key: "check" }, { key: "count", r: true }, { key: "detail" }]} rows={q.data.issues} empty="No issues found." /></div>
          <div><h3>Coverage</h3><DataTable maxHeight={300} cols={[{ key: "symbol" }, { key: "kind" }, { key: "first", f: (r) => r.first.slice(0, 10) }, { key: "last", f: (r) => r.last.slice(0, 10) }, { key: "bars", r: true, f: (r) => num(r.bars, 0) },
            { key: "missing_sessions", label: "missing", r: true }, { key: "zero_volume_bars", label: "zero-vol", r: true }]} rows={q.data.coverage} /></div>
        </div>
      </Card></div>}
      <Loading on={q.loading} what="Checking quality" /><Err e={q.error} />
      <div style={{ marginTop: 14 }}><Card title="News & event store">
        <p>{ev.data?.count ?? 0} events stored. {ev.data?.note}. Queries are always “as of” a timestamp, so a headline cannot be read before it was published.</p>
      </Card></div>
    </Page>
  );
}

function Observatory() {
  const src = useApi<any>("/evidence/sources", 60000);
  const ser = useApi<any>("/evidence/series", 60000);
  const integ = useApi<any>("/data/integrity", 60000);
  const rows = src.data?.sources || [];
  const authorized = rows.filter((r: any) => r.authorized).length;
  const failing = rows.filter((r: any) => r.last_attempt && r.last_attempt.status !== "ok").length;
  const q = integ.data?.quarantine || [];
  return (
    <section data-testid="observatory" style={{ marginBottom: 14 }}>
      <div className="stats" style={{ marginBottom: 14 }}>
        <Stat k="Evidence sources" v={rows.length || "—"} h={`${authorized} authorized for automated access`} />
        <Stat k="Series stored" v={ser.data?.series?.length ?? "—"} h={`${num((ser.data?.series || []).reduce((a: number, r: any) => a + r.observations, 0), 0)} observations`} />
        <Stat k="Sources failing" v={failing} tone={failing ? "down" : undefined} h="last attempt not ok" />
        <Stat k="Candles refused today" v={num(q.reduce((a: number, r: any) => a + r.candles, 0), 0)} h={integ.data?.started ? `live account, ${integ.data.day}` : "no live account"} />
      </div>
      <Card title="Evidence sources" right={<span className="dim">Only operator-authorized sources are fetched. Every number links to its stored source document.</span>}>
        <DataTable wrap maxHeight={330} cols={[
          { key: "name", label: "source", f: (r: any) => <span><b>{r.name}</b><br /><span className="dim">{r.owner}</span></span> },
          { key: "authorized", label: "access", f: (r: any) => <span><Badge s={r.authorized ? "authorized" : "not authorized"} tone={r.authorized ? "good" : "warn"} /><br /><span className="dim">{r.access}</span></span> },
          { key: "last_attempt", label: "last attempt", f: (r: any) => r.last_attempt ? <span><Badge s={r.last_attempt.status} tone={r.last_attempt.status === "ok" ? "good" : "crit"} /> <span className="dim">{String(r.last_attempt.finished_at).replace("T", " ").slice(0, 16)} UTC</span></span> : <span className="dim">never</span> },
          { key: "observations", label: "observations", r: true, f: (r: any) => num(r.observations, 0) },
          { key: "coverage_to", label: "covers", f: (r: any) => r.coverage_from ? `${r.coverage_from} → ${r.coverage_to}` : "—" },
          { key: "licence", label: "licence and limits", f: (r: any) => <span className="dim">{r.licence}{r.notes ? ` — ${r.notes}` : ""}</span> },
        ]} rows={rows} empty="No sources registered." />
      </Card>
      <div className="grid g2" style={{ marginTop: 14 }}>
        <Card title="Market-data integrity (live account)">
          {!integ.data?.started ? <div className="empty">No live account is open.</div> : <>
            <KV items={[["provider answers kept today", `${num(integ.data.raw_payloads.answers, 0)} (${num(integ.data.raw_payloads.refused, 0)} refused by the provider)`],
              ["discrepancies vs a reference", `${integ.data.discrepancies.length}`]]} />
            <DataTable wrap maxHeight={200} cols={[{ key: "reason", label: "refused candles: reason" }, { key: "candles", r: true }, { key: "symbols", r: true },
              { key: "first", label: "between", f: (r: any) => `${String(r.first).slice(11, 16)}–${String(r.last).slice(11, 16)}` }]} rows={q} empty="No candles refused today." />
            {integ.data.discrepancies.length > 0 && <DataTable wrap maxHeight={200} cols={[{ key: "symbol" }, { key: "field" }, { key: "ours", r: true }, { key: "theirs", r: true },
              { key: "rel_diff", label: "diff", r: true, f: (r: any) => r.rel_diff == null ? "—" : `${(r.rel_diff * 100).toFixed(2)}%` },
              { key: "independent", label: "reference", f: (r: any) => r.independent ? "independent" : "same provider" }]} rows={integ.data.discrepancies} />}
          </>}
        </Card>
        <Card title="Stored series (point in time)">
          <DataTable wrap maxHeight={300} cols={[{ key: "entity" }, { key: "metric" }, { key: "observations", r: true },
            { key: "to", label: "latest period", f: (r: any) => r.to }, { key: "source" }]} rows={ser.data?.series} empty="No series yet. An operator authorizes a source, then `nseql evidence-sync`." />
        </Card>
      </div>
    </section>
  );
}
