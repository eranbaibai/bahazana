"""Arbitrage board: the same company traded at home and in New York.

The goal is sentiment, not trading: how much more (or less) US investors pay for a share than investors in its home
market. No AI. Prices come from a Google Sheet of GOOGLEFINANCE formulas, published read-only: one request a scan.

Output: out/arb.enc, encrypted with the site key, read by the "ארביטראז'" tab.
"""
from __future__ import annotations

import json
import time
import csv
import io
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

# id, Hebrew name, country, sector, US symbol, home symbol, ADR ratio (home shares per US share), overlap with NY hours
PAIRS = [
    # Israel: Tel Aviv vs New York (prices in Tel Aviv are in agorot)
    ("TEVA", "טבע", "ישראל", "פארמה", "TEVA", "TEVA.TA", 1, True),
    ("ESLT", "אלביט מערכות", "ישראל", "ביטחון", "ESLT", "ESLT.TA", 1, True),
    ("NICE", "נייס", "ישראל", "תוכנה", "NICE", "NICE.TA", 1, True),
    ("ICL", "כיל", "ישראל", "כימיקלים", "ICL", "ICL.TA", 1, True),
    ("TSEM", "טאואר", "ישראל", "שבבים", "TSEM", "TSEM.TA", 1, True),
    ("NVMI", "נובה", "ישראל", "שבבים", "NVMI", "NVMI.TA", 1, True),
    ("CAMT", "קמטק", "ישראל", "שבבים", "CAMT", "CAMT.TA", 1, True),
    ("ORA", "אורמת", "ישראל", "אנרגיה", "ORA", "ORA.TA", 1, True),
    ("ENLT", "אנלייט", "ישראל", "אנרגיה", "ENLT", "ENLT.TA", 1, True),
    # The world: home market vs New York
    ("TSM", "TSMC", "טייוואן", "שבבים", "TSM", "2330.TW", 5, False),
    ("ASML", "ASML", "הולנד", "שבבים", "ASML", "ASML.AS", 1, True),
    ("SAP", "SAP", "גרמניה", "תוכנה", "SAP", "SAP.DE", 1, True),
    ("NVO", "נובו נורדיסק", "דנמרק", "פארמה", "NVO", "NOVO-B.CO", 1, True),
    ("NVS", "נוברטיס", "שווייץ", "פארמה", "NVS", "NOVN.SW", 1, True),
    ("AZN", "אסטרזניקה", "בריטניה", "פארמה", "AZN", "AZN.L", 1, True),
    ("SHEL", "של", "בריטניה", "אנרגיה", "SHEL", "SHEL.L", 2, True),
    ("BP", "BP", "בריטניה", "אנרגיה", "BP", "BP.L", 6, True),
    ("HSBC", "HSBC", "בריטניה", "בנקים", "HSBC", "HSBA.L", 5, True),
    ("UL", "יוניליוור", "בריטניה", "צריכה", "UL", "ULVR.L", 1, True),
    ("BABA", "עליבאבא", "סין", "אינטרנט", "BABA", "9988.HK", 8, False),
    ("JD", "JD.com", "סין", "אינטרנט", "JD", "9618.HK", 2, False),
    ("BIDU", "באידו", "סין", "אינטרנט", "BIDU", "9888.HK", 8, False),
    ("INFY", "אינפוסיס", "הודו", "תוכנה", "INFY", "INFY.NS", 1, False),
    ("HDB", "HDFC בנק", "הודו", "בנקים", "HDB", "HDFCBANK.NS", 3, False),
    ("IBN", "ICICI בנק", "הודו", "בנקים", "IBN", "ICICIBANK.NS", 2, False),
    ("BHP", "BHP", "אוסטרליה", "כרייה", "BHP", "BHP.AX", 2, False),
    ("VALE", "וואלה", "ברזיל", "כרייה", "VALE", "VALE3.SA", 1, True),
    ("PBR", "פטרובראס", "ברזיל", "אנרגיה", "PBR", "PETR3.SA", 2, True),
]
SUBUNIT = {"ILA": ("ILS", 100), "GBp": ("GBP", 100), "GBX": ("GBP", 100), "ZAc": ("ZAR", 100)}
FX = ["ILS", "TWD", "EUR", "DKK", "CHF", "GBP", "HKD", "INR", "AUD", "BRL"]
# Prices come from a Google Sheet with GOOGLEFINANCE formulas, published read-only. One request per scan, no quota.
SHEET_ID = os.environ.get("ARB_SHEET_ID") or "16MjnlJOZPTQ76nIQVumI_CXLP3IpAtHGiyyOEma58yg"
SHEET_URL = "https://docs.google.com/spreadsheets/d/{id}/export?format=csv&gid=0"
# Yahoo-style symbol (used in PAIRS) -> Google Finance ticker. Tokyo is missing: GOOGLEFINANCE returns #N/A for it.
GOOGLE = {
    "TEVA.TA": "TLV:TEVA", "ESLT.TA": "TLV:ESLT", "NICE.TA": "TLV:NICE", "ICL.TA": "TLV:ICL", "TSEM.TA": "TLV:TSEM",
    "NVMI.TA": "TLV:NVMI", "CAMT.TA": "TLV:CAMT", "ORA.TA": "TLV:ORA", "ENLT.TA": "TLV:ENLT",
    "2330.TW": "TPE:2330", "ASML.AS": "AMS:ASML", "SAP.DE": "ETR:SAP", "NOVO-B.CO": "CPH:NOVO-B", "NOVN.SW": "SWX:NOVN",
    "AZN.L": "LON:AZN", "SHEL.L": "LON:SHEL", "BP.L": "LON:BP", "HSBA.L": "LON:HSBA", "ULVR.L": "LON:ULVR",
    "9988.HK": "HKG:9988", "9618.HK": "HKG:9618", "9888.HK": "HKG:9888",
    "INFY.NS": "NSE:INFY", "HDFCBANK.NS": "NSE:HDFCBANK", "ICICIBANK.NS": "NSE:ICICIBANK",
    "BHP.AX": "ASX:BHP", "VALE3.SA": "BVMF:VALE3", "PETR3.SA": "BVMF:PETR3",
}
RATIO_SUSPECT = 25.0   # a gap this large means a wrong ratio or bad data, never sentiment
SYNC_MINUTES = 60      # both prices within this window -> a true like-for-like comparison
LIVE_MINUTES = 45      # Google's data is delayed up to ~20 minutes; a trade newer than this means the market is open
HISTORY_DAYS = 60


def _iso(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat() if ts else None


def sheet_rows() -> list:
    """The sheet layout, also used to build it: symbol, Google ticker, then formulas for price, currency, trade time
    (Unix seconds, the sheet's time zone is UTC) and the previous close."""
    rows = []
    for sym in [s for pr in PAIRS for s in (pr[4], pr[5])]:
        rows.append([sym, GOOGLE.get(sym, sym)])
    for c in FX:
        rows.append([f"{c}=X", f"CURRENCY:USD{c}"])
    out = [["symbol", "google", "price", "currency", "time", "prev"]]
    for n, (sym, g) in enumerate(rows, start=2):
        out.append([sym, g, f'=IFERROR(GOOGLEFINANCE(B{n}),"")' if g.startswith("CURRENCY:") else f'=IFERROR(GOOGLEFINANCE(B{n},"price"),"")',
                    f'=IFERROR(GOOGLEFINANCE(B{n},"currency"),"")' if not g.startswith("CURRENCY:") else "",
                    f'=IFERROR(ROUND((GOOGLEFINANCE(B{n},"tradetime")-DATE(1970,1,1))*86400),"")' if not g.startswith("CURRENCY:") else "",
                    f'=IFERROR(GOOGLEFINANCE(B{n},"closeyest"),"")' if not g.startswith("CURRENCY:") else ""])
    return out


def _fetch_sheet() -> tuple:
    """{symbol: quote} from the published sheet, and a short status for the log."""
    if not SHEET_ID or SHEET_ID.startswith("__"):
        return {}, "no sheet"
    try:
        r = requests.get(SHEET_URL.format(id=SHEET_ID), timeout=20)
    except requests.RequestException as exc:
        return {}, type(exc).__name__
    if r.status_code != 200 or "text/csv" not in r.headers.get("Content-Type", ""):
        return {}, f"HTTP {r.status_code}"
    now, out = time.time(), {}
    for row in list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))[1:]:
        row = (row + [""] * 6)[:6]
        sym, _g, price, cur, ts, prev = [x.strip() for x in row]
        try:
            price = float(price.replace(",", ""))
        except ValueError:
            continue
        if price <= 0:
            continue
        try:
            ts = float(ts.replace(",", "")) if ts else (now if sym.endswith("=X") else None)
        except ValueError:
            ts = None
        try:
            prev = float(prev.replace(",", "")) if prev else None
        except ValueError:
            prev = None
        out[sym] = {"price": price, "time": ts, "cur": cur or (sym[:-2] if sym.endswith("=X") else ""),
                    "prev": prev, "fetched": now}
    return out, f"{len(out)} prices"


def _local(c: dict) -> tuple:
    """(price in the main currency unit, currency)."""
    cur, div = SUBUNIT.get(c.get("cur", ""), (c.get("cur", ""), 1))
    return c["price"] / div, cur


def run(prev_dir: Path, out_dir: Path, key: bytes, encrypt, decrypt, log=print) -> dict:
    prev = {}
    p = prev_dir / "arb.enc"
    if p.exists():
        try:
            prev = json.loads(decrypt(key, json.loads(p.read_text())))
        except Exception:  # noqa: BLE001 - a broken old file only costs the history
            prev = {}
    cache, history = prev.get("cache", {}), prev.get("history", {})
    now_dt = datetime.now(timezone.utc)
    now = now_dt.timestamp()

    symbols = [s for pr in PAIRS for s in (pr[4], pr[5])] + [f"{c}=X" for c in FX]
    fresh, status = _fetch_sheet()
    cache.update(fresh)
    cache = {s: c for s, c in cache.items() if s in set(symbols)}
    fetched, failed = len(fresh), len(symbols) - len(fresh)

    def fx(cur: str) -> float | None:
        if cur == "USD":
            return 1.0
        c = cache.get(f"{cur}=X")
        return c["price"] if c and c.get("price") else None

    pairs, today = [], now_dt.strftime("%Y-%m-%d")
    for pid, he, country, sector, us_sym, home_sym, ratio, overlap in PAIRS:
        us, home = cache.get(us_sym), cache.get(home_sym)
        row = {"id": pid, "he": he, "country": country, "sector": sector, "ratio": ratio, "overlap": overlap,
               "us_sym": us_sym, "home_sym": home_sym}
        if not us or not home:
            row["warn"] = "אין נתונים"
            pairs.append(row)
            continue
        hp, hcur = _local(home)
        rate = fx(hcur)
        if not rate:
            row["warn"] = "אין שער מטבע"
            pairs.append(row)
            continue
        parity_usd = hp / rate * ratio
        gap = (us["price"] / parity_usd - 1) * 100
        live = lambda c: bool(c.get("time") and now - c["time"] <= LIVE_MINUTES * 60)  # noqa: E731
        synced = bool(us.get("time") and home.get("time") and abs(us["time"] - home["time"]) <= SYNC_MINUTES * 60)
        row.update(us_price=round(us["price"], 4), us_time=_iso(us.get("time")), us_live=live(us),
                   us_chg=round((us["price"] / us["prev"] - 1) * 100, 2) if us.get("prev") else None,
                   home_price=round(hp, 4), home_cur=hcur, home_time=_iso(home.get("time")), home_live=live(home),
                   home_chg=round((home["price"] / home["prev"] - 1) * 100, 2) if home.get("prev") else None,
                   parity_usd=round(parity_usd, 4), parity_local=round(us["price"] / ratio * rate, 4),
                   gap=round(gap, 2), synced=synced)
        if abs(gap) > RATIO_SUSPECT:
            row["warn"] = "פער חריג: ייתכן יחס המרה שגוי"
        else:
            # one value a day: the last like-for-like reading, or for markets that never overlap, the latest one
            if synced or not overlap:
                history.setdefault(pid, {})[today] = round(gap, 2)
            past = [v for d, v in sorted(history.get(pid, {}).items()) if d < today][-30:]
            if len(past) >= 5:
                avg = sum(past) / len(past)
                row.update(avg30=round(avg, 2), dev=round(gap - avg, 2), days=len(past))
            yday = [v for d, v in sorted(history.get(pid, {}).items()) if d < today]
            if yday:
                row["yday"] = yday[-1]
        pairs.append(row)

    cut = (now_dt - timedelta(days=HISTORY_DAYS)).strftime("%Y-%m-%d")
    history = {k: {d: v for d, v in h.items() if d >= cut} for k, h in history.items()}
    data = {"updated": now_dt.isoformat(), "pairs": pairs, "history": history, "cache": cache,
            "fx": {c: fx(c) for c in FX}, "fetch": {"ok": fetched, "missing": failed, "status": status}}
    if not any("gap" in r for r in pairs) and prev.get("pairs"):
        data["pairs"], data["stale"] = prev["pairs"], True  # nothing came back: keep showing the last good board
    (out_dir / "arb.enc").write_text(json.dumps(encrypt(key, json.dumps(data, ensure_ascii=False))))
    stats = {"pairs": sum(1 for r in pairs if "gap" in r), "of": len(PAIRS), "sheet": status,
             "suspect": sum(1 for r in pairs if r.get("warn"))}
    log(f"arbitrage: {stats['pairs']}/{stats['of']} pairs, sheet: {status}")
    return stats
