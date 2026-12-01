"""Source registry and connectors for the evidence warehouse (services/data/evidence.py).

Every source the operator asked about is registered, including the ones that cannot be automated, so the Data
Observatory shows what is available, what is blocked and why. A connector runs only for a source the OPERATOR has
authorized (`nseql evidence-authorize <source> --operator <name>`), and only against the source's listed hosts.

Implemented connectors (real endpoints, checked 2026-12-01):
  ecb_exr        ECB Data Portal SDMX API, euro foreign exchange reference rates (INR, USD per EUR), CSV
  ust_yields     US Treasury daily par yield curve rates, CSV

Registered without an automated connector (and why) are listed in SOURCES with `access` and `notes`.
"""
from __future__ import annotations

import csv
import io
from datetime import date, datetime

from nseql.data.evidence import EvidenceStore, Fetcher, Source, _now

SOURCES = [
    Source("ecb_exr", "ECB euro foreign exchange reference rates", "European Central Bank",
           "https://data.ecb.europa.eu/help/api/overview", "documented API (SDMX REST, CSV)", ["data-api.ecb.europa.eu"],
           "ECB: free reuse with attribution; reference rates are for information only, not executable quotes",
           frequency="daily (TARGET business days)", expected_delay="published around 16:00 CET the same day",
           coverage="1999 onwards", min_interval_s=2.0),
    Source("ust_yields", "US Treasury daily par yield curve rates", "U.S. Department of the Treasury",
           "https://home.treasury.gov/treasury-daily-interest-rate-data-service", "official download (CSV)", ["home.treasury.gov"],
           "US government work: public domain", frequency="daily (US business days)",
           expected_delay="published end of the US business day", coverage="1990 onwards", min_interval_s=2.0),
    Source("rbi_dbie", "RBI Database on Indian Economy", "Reserve Bank of India", "https://data.rbi.org.in/",
           "manual import", ["data.rbi.org.in"], "RBI terms of use; check before redistribution",
           notes="DBIE is a web application without a documented public API; series are downloaded by the operator and "
                 "imported. Automated access is not attempted."),
    Source("mospi", "MoSPI eSankhyiki (CPI, IIP, GDP)", "Ministry of Statistics and Programme Implementation",
           "https://esankhyiki.mospi.gov.in/", "documented API (specification not reachable from the lab)", ["api.mospi.gov.in"],
           "Government of India open data terms", frequency="monthly / quarterly with a release calendar",
           notes="api.mospi.gov.in serves a Swagger page whose specification could not be loaded; manual CSV import until "
                 "the endpoint documentation is confirmed."),
    Source("nse_filings", "NSE corporate announcements, results, actions, bulk deals", "National Stock Exchange of India",
           "https://www.nseindia.com/", "manual import", ["www.nseindia.com"], "NSE terms of use: automated extraction not permitted "
           "without a data licence", cost="licensed feed is paid", notes="Bhavcopy and corporate-action CSV imports exist."),
    Source("bse_filings", "BSE corporate filings and results", "BSE Ltd", "https://www.bseindia.com/", "manual import",
           ["www.bseindia.com"], "BSE terms of use; licensed feeds for automated access", cost="licensed feed is paid"),
    Source("sebi", "SEBI announcements and market statistics", "Securities and Exchange Board of India", "https://www.sebi.gov.in/",
           "manual import", ["www.sebi.gov.in"], "SEBI website terms", notes="No documented data API."),
    Source("nsdl_fpi", "NSDL FPI investment flows", "NSDL", "https://www.fpi.nsdl.co.in/", "manual import", ["www.fpi.nsdl.co.in"],
           "NSDL website terms", expected_delay="daily provisional, revised later",
           notes="Provisional and final figures are separate revisions."),
    Source("amfi_nav", "AMFI mutual fund NAV", "Association of Mutual Funds in India", "https://www.amfiindia.com/net-asset-value",
           "official download (text)", ["portal.amfiindia.com"], "AMFI: published for public information",
           frequency="daily", notes="NAVAll.txt now redirects to portal.amfiindia.com; parsed by services/data/funds.py."),
    Source("sec_edgar", "SEC EDGAR filings and XBRL facts", "U.S. Securities and Exchange Commission", "https://www.sec.gov/os/accessing-edgar-data",
           "documented API", ["data.sec.gov"], "public; fair access: max 10 requests/s and a declared contact in the User-Agent",
           rate_limit="10 requests per second", notes="Blocked until the operator chooses the contact to declare."),
    Source("fred", "FRED / ALFRED economic data and vintages", "Federal Reserve Bank of St. Louis", "https://fred.stlouisfed.org/docs/api/",
           "documented API", ["api.stlouisfed.org"], "FRED terms of use", auth="free API key", rate_limit="120 requests per minute",
           notes="Needs the operator's free API key; ALFRED vintages give real-time periods (vintage_at)."),
    Source("cftc_cot", "CFTC Commitments of Traders", "U.S. Commodity Futures Trading Commission", "https://publicreporting.cftc.gov/",
           "documented API (Socrata)", ["publicreporting.cftc.gov"], "public", frequency="weekly (Friday, data as of Tuesday)",
           notes="Host not yet allowed in the lab's network."),
]


def register_all(store: EvidenceStore) -> None:
    for s in SOURCES:
        store.register(s)


# ------------------------------------------------------------------ parsers (pure: tested on real captured answers)
def parse_ecb_csv(text: str) -> list[dict]:
    rows = []
    for r in csv.DictReader(io.StringIO(text)):
        v = r.get("OBS_VALUE", "").strip()
        rows.append({"currency": r.get("CURRENCY"), "denom": r.get("CURRENCY_DENOM"), "period": r.get("TIME_PERIOD"),
                     "value": float(v) if v else None, "status": r.get("OBS_STATUS")})
    return rows


def parse_treasury_csv(text: str) -> list[dict]:
    rows = []
    rd = csv.DictReader(io.StringIO(text))
    for r in rd:
        d = datetime.strptime(r["Date"], "%m/%d/%Y").date().isoformat()
        for k, v in r.items():
            if k == "Date":
                continue
            v = (v or "").strip()
            rows.append({"period": d, "tenor": k.strip(), "value": float(v) if v else None})
    return rows


# ------------------------------------------------------------------ connectors
def sync_ecb(store: EvidenceStore, fetcher: Fetcher, currencies=("INR", "USD"), last_n: int = 30) -> dict:
    started, n = _now(), 0
    for cur in currencies:
        url = f"https://data-api.ecb.europa.eu/service/data/EXR/D.{cur}.EUR.SP00.A?lastNObservations={last_n}&format=csvdata"
        _, body, ctype = fetcher.get("ecb_exr", url)
        doc = store.add_document("ecb_exr", url, body, ctype)
        for r in parse_ecb_csv(body.decode("utf-8", "replace")):
            if not r["period"]:
                continue
            res = store.add_observation(source_id="ecb_exr", entity=f"{r['currency']}/{r['denom']}", metric="ECB reference rate",
                                        value=r["value"], unit=f"{r['currency']} per 1 {r['denom']}", currency=r["currency"],
                                        period_start=r["period"], period_end=r["period"], effective_date=r["period"],
                                        published_at=f"{r['period']}T15:00:00Z", doc_id=doc, parse_method="SDMX csvdata",
                                        quality="ok" if r["status"] in (None, "", "A") else f"status {r['status']}",
                                        limitations="publication time = the ECB's documented ~16:00 CET daily release, not a per-row "
                                                    "timestamp; a reference rate, not an executable quote", source_url=url,
                                        expected_freshness="1 business day")
            n += res["status"] != "unchanged"
    store.log("ecb_exr", "ok", n, f"{len(currencies)} series", started_at=started)
    return {"source": "ecb_exr", "new_or_revised": n}


def sync_treasury(store: EvidenceStore, fetcher: Fetcher, year: int | None = None) -> dict:
    year = year or date.today().year
    started, n = _now(), 0
    url = (f"https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv/{year}/all"
           f"?type=daily_treasury_yield_curve&field_tdr_date_value={year}&page&_format=csv")
    _, body, ctype = fetcher.get("ust_yields", url)
    doc = store.add_document("ust_yields", url, body, ctype)
    for r in parse_treasury_csv(body.decode("utf-8", "replace")):
        res = store.add_observation(source_id="ust_yields", entity=f"UST {r['tenor']}", metric="par yield", value=r["value"],
                                    unit="percent", currency="USD", period_start=r["period"], period_end=r["period"],
                                    effective_date=r["period"], published_at=f"{r['period']}T23:00:00Z", doc_id=doc,
                                    parse_method="Treasury CSV", source_url=url, expected_freshness="1 US business day",
                                    limitations="publication time = end of the US business day (Treasury's schedule), not a per-row "
                                                "timestamp; values can be revised, and revisions are kept")
        n += res["status"] != "unchanged"
    store.log("ust_yields", "ok", n, f"year {year}", started_at=started)
    return {"source": "ust_yields", "new_or_revised": n}


CONNECTORS = {"ecb_exr": sync_ecb, "ust_yields": sync_treasury}


def sync_authorized(store: EvidenceStore, fetcher: Fetcher | None = None) -> list[dict]:
    """Run every connector whose source the operator authorized. A failing source is logged and the others continue."""
    fetcher = fetcher or Fetcher(store)
    out = []
    for sid, fn in CONNECTORS.items():
        src = store.source(sid)
        if not src or not src["authorized"]:
            out.append({"source": sid, "status": "not authorized"})
            continue
        try:
            out.append({**fn(store, fetcher), "status": "ok"})
        except Exception as e:  # noqa: BLE001 - one source failing never stops the others
            out.append({"source": sid, "status": "failed", "detail": f"{type(e).__name__}: {e}"[:300]})
    return out
