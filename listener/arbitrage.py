"""Arbitrage board: the same company traded at home and in New York.

The goal is sentiment, not trading: how much more (or less) US investors pay for a share than investors in its home
market. No AI. Prices come from Yahoo Finance's free chart data, fetched only for markets that are open, so a scan
costs a handful of requests.

Output: out/arb.enc, encrypted with the site key, read by the "ארביטראז'" tab.
"""
from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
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
    ("TM", "טויוטה", "יפן", "רכב", "TM", "7203.T", 10, False),
    ("SONY", "סוני", "יפן", "צריכה", "SONY", "6758.T", 1, False),
    ("MUFG", "MUFG", "יפן", "בנקים", "MUFG", "8306.T", 1, False),
    ("INFY", "אינפוסיס", "הודו", "תוכנה", "INFY", "INFY.NS", 1, False),
    ("HDB", "HDFC בנק", "הודו", "בנקים", "HDB", "HDFCBANK.NS", 3, False),
    ("IBN", "ICICI בנק", "הודו", "בנקים", "IBN", "ICICIBANK.NS", 2, False),
    ("BHP", "BHP", "אוסטרליה", "כרייה", "BHP", "BHP.AX", 2, False),
    ("VALE", "וואלה", "ברזיל", "כרייה", "VALE", "VALE3.SA", 1, True),
    ("PBR", "פטרובראס", "ברזיל", "אנרגיה", "PBR", "PETR3.SA", 2, True),
]
SUBUNIT = {"ILA": ("ILS", 100), "GBp": ("GBP", 100), "GBX": ("GBP", 100), "ZAc": ("ZAR", 100)}
FX = ["ILS", "TWD", "EUR", "DKK", "CHF", "GBP", "HKD", "JPY", "INR", "AUD", "BRL"]
HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
           "Accept": "application/json"}
HOSTS = ["https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com"]
RATIO_SUSPECT = 25.0   # a gap this large means a wrong ratio or bad data, never sentiment
SYNC_MINUTES = 60      # both prices within this window -> a true like-for-like comparison
HISTORY_DAYS = 60


def _iso(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat() if ts else None


def _chart(sym: str) -> dict | None:
    for host in HOSTS:
        try:
            r = requests.get(f"{host}/v8/finance/chart/{sym}", params={"range": "1d", "interval": "15m"},
                             headers=HEADERS, timeout=12)
            if r.status_code == 429:
                return {"_err": "429"}
            if r.status_code != 200:
                continue
            res = (r.json().get("chart") or {}).get("result") or []
            meta = res[0].get("meta", {}) if res else {}
            if meta.get("regularMarketPrice") is None:
                continue
            reg = (meta.get("currentTradingPeriod") or {}).get("regular") or {}
            return {"price": float(meta["regularMarketPrice"]), "time": meta.get("regularMarketTime"),
                    "cur": meta.get("currency") or "", "start": reg.get("start"), "end": reg.get("end"),
                    "prev": meta.get("chartPreviousClose") or meta.get("previousClose"),
                    "fetched": time.time()}
        except (requests.RequestException, ValueError, KeyError, TypeError, IndexError):
            continue
    return None


def _due(c: dict | None, now: float) -> bool:
    """Fetch only what can have changed: a market that is open (or just closed), or data older than 6 hours."""
    if not c or not c.get("price"):
        return True
    if now - c.get("fetched", 0) > 6 * 3600:
        return True
    start, end = c.get("start"), c.get("end")
    if start and end:
        return start - 600 <= now <= end + 1800
    return now - c.get("fetched", 0) > 1800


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
    weekend = now_dt.weekday() >= 5
    todo = [] if weekend and cache else [s for s in symbols if _due(cache.get(s), now)]
    fetched = failed = 0
    if todo:
        with ThreadPoolExecutor(4) as pool:
            for sym, res in zip(todo, pool.map(_chart, todo)):
                if res and "_err" not in res:
                    cache[sym] = res
                    fetched += 1
                else:
                    failed += 1
    cache = {s: c for s, c in cache.items() if s in set(symbols)}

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
        live = lambda c: bool(c.get("start") and c.get("end") and c["start"] <= now <= c["end"] + 300)  # noqa: E731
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
            "fx": {c: fx(c) for c in FX}, "fetch": {"due": len(todo), "ok": fetched, "failed": failed}}
    if not any("gap" in r for r in pairs) and prev.get("pairs"):
        data["pairs"], data["stale"] = prev["pairs"], True  # nothing came back: keep showing the last good board
    (out_dir / "arb.enc").write_text(json.dumps(encrypt(key, json.dumps(data, ensure_ascii=False))))
    stats = {"pairs": sum(1 for r in pairs if "gap" in r), "of": len(PAIRS), "requests": len(todo),
             "failed": failed, "suspect": sum(1 for r in pairs if r.get("warn"))}
    log(f"arbitrage: {stats['pairs']}/{stats['of']} pairs, {stats['requests']} requests, {failed} failed")
    return stats
