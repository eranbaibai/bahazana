#!/usr/bin/env python3
"""בהאזנה - one scan of the 45-name watchlist, run by GitHub Actions every ~10 minutes.

  prev/  = the currently published site (gh-pages), to carry history and "already seen" state
  out/   = the new site to publish: static files from site/ + alerts.enc (encrypted) + state.json

Nothing readable is written to the logs or the public files: headlines live only inside alerts.enc,
encrypted with DESK_PASSWORD (a repository secret).

Secrets / variables (Settings > Secrets and variables > Actions):
  DESK_PASSWORD     required  - same password the site asks for
  AI_API_KEY        optional  - free key for the AI filter (default service: Google Gemini)
  AI_BASE_URL       optional  - any OpenAI-compatible endpoint (Groq, OpenRouter...)
  AI_MODEL          optional  - model name
  AI_MIN_SCORE      optional  - 1-5, default 3
  FINNHUB_API_KEY, SEC_USER_AGENT, ALERT_WEBHOOK_URL  optional
"""

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

import feedparser
import requests
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ROOT = Path(__file__).resolve().parent.parent

WATCHLIST: Dict[str, Dict[str, str]] = {
    "TSM": {"name": "TSMC", "cik": "0001046179"},
    "AMZN": {"name": "Amazon", "cik": "0001018724"},
    "CSCO": {"name": "Cisco", "cik": "0000858877"},
    "GOOGL": {"name": "Alphabet", "cik": "0001652044"},
    "MSFT": {"name": "Microsoft", "cik": "0000789019"},
    "QCOM": {"name": "Qualcomm", "cik": "0000804328"},
    "UBER": {"name": "Uber", "cik": "0001543151"},
    "NEE": {"name": "NextEra Energy", "cik": "0000753308"},
    "RIO": {"name": "Rio Tinto", "cik": "0000863064"},
    "WFC": {"name": "Wells Fargo", "cik": "0000072971"},
    "ICE": {"name": "Intercontinental Exchange", "cik": "0001571949"},
    "CRH": {"name": "CRH", "cik": "0000849395"},
    "MSI": {"name": "Motorola Solutions", "cik": "0000068505"},
    "ARM": {"name": "Arm Holdings", "cik": "0001973239"},
    "ANET": {"name": "Arista Networks", "cik": "0001596532"},
    "PANW": {"name": "Palo Alto Networks", "cik": "0001327567"},
    "ASML": {"name": "ASML", "cik": "0000937966"},
    "AMT": {"name": "American Tower", "cik": "0001053507"},
    "JPM": {"name": "JPMorgan Chase", "cik": "0000019617"},
    "ADM": {"name": "Archer-Daniels-Midland", "cik": "0000007084"},
    "META": {"name": "Meta Platforms", "cik": "0001326801"},
    "TTE": {"name": "TotalEnergies", "cik": "0000879764"},
    "IBKR": {"name": "Interactive Brokers", "cik": "0001381197"},
    "CAT": {"name": "Caterpillar", "cik": "0000018230"},
    "CF": {"name": "CF Industries", "cik": "0001324404"},
    "BBVA": {"name": "BBVA", "cik": "0000842180"},
    "JP": {"name": "JP", "cik": ""},
    "ANT": {"name": "Anthropic", "cik": "0002130357"},
    "AXON": {"name": "Axon Enterprise", "cik": "0001069183"},
    "PLTR": {"name": "Palantir", "cik": "0001321655"},
    "AKAM": {"name": "Akamai", "cik": "0001086222"},
    "MELI": {"name": "MercadoLibre", "cik": "0001099590"},
    "MTX": {"name": "Minerals Technologies", "cik": "0000891014"},
    "NFLX": {"name": "Netflix", "cik": "0001065280"},
    "PBR": {"name": "Petrobras", "cik": "0001119639"},
    "HOOD": {"name": "Robinhood", "cik": "0001783879"},
    "APP": {"name": "AppLovin", "cik": "0001751008"},
    "ADI": {"name": "Analog Devices", "cik": "0000006281"},
    "NTR": {"name": "Nutrien", "cik": "0001725964"},
    "EBAY": {"name": "eBay", "cik": "0001065088"},
    "SHOP": {"name": "Shopify", "cik": "0001594805"},
    "LLY": {"name": "Eli Lilly", "cik": "0000059478"},
    "SU": {"name": "Suncor Energy", "cik": "0000311337"},
    "PNR": {"name": "Pentair", "cik": "0000077360"},
    "CIEN": {"name": "Ciena", "cik": "0000936395"},
}


def env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


PASSWORD = os.environ.get("DESK_PASSWORD", "")
FINNHUB_API_KEY = env("FINNHUB_API_KEY")
WEBHOOK_URL = env("ALERT_WEBHOOK_URL")
AI_API_KEY = env("AI_API_KEY")
AI_BASE_URL = env("AI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai").rstrip("/")
AI_MODEL = env("AI_MODEL", "gemini-flash-lite-latest")
AI_MIN_SCORE = int(env("AI_MIN_SCORE", "3"))
SEC_HEADERS = {
    "User-Agent": env("SEC_USER_AGENT", "Bahazana Watchlist/1.0 (contact@example.com)"),
    "Accept-Encoding": "gzip, deflate",
}
KEEP_DAYS = 14
MAX_ALERTS = 2500
SEEN_DAYS = 10

CATEGORY_HE = {
    "filing": "דיווח רשמי", "earnings": "דוחות", "guidance": "תחזית", "m&a": "מיזוגים ורכישות",
    "analyst": "המלצת אנליסט", "regulatory": "רגולציה", "legal": "משפטי", "security": "אבטחת מידע",
    "product": "מוצר", "partnership": "שיתוף פעולה / חוזה", "management": "הנהלה",
    "capital": "הון, דיבידנד ורכישה עצמית", "index": "מדדים", "sector": "ענף ומאקרו",
    "market_chatter": "רעש שוק", "off_topic": "לא קשור לחברה", "duplicate": "כפילות", "other": "אחר",
}

JUNK_PATTERNS = [
    r"\bprice prediction\b", r"\bstock forecast\b", r"\bprice forecast\b", r"\bshould you buy\b",
    r"\bis it time to buy\b", r"\bbetter buy\b", r"\btop \d+ stocks?\b", r"\bstocks? to buy\b",
    r"\bstocks? to watch\b", r"\bmillionaire\b", r"\bbuy and hold forever\b", r"\bunstoppable\b",
    r"\b(\d+|two|three|four|five) reasons to\b", r"\bdividend stocks? to\b",
]
JUNK_SOURCES = ["motley fool", "fool.com", "zacks", "investorplace", "247wallst", "24/7 wall st", "coincodex"]

SYSTEM_PROMPT = """You filter breaking news for a professional institutional equity investor. Be strict: signal, not noise.
You get a numbered list of headlines, each tagged with the company it was found for, plus RECENT headlines already shown per company.

For EVERY item return an entry in:
{"results":[{"i":<number>,"about_company":true|false,"score":1-5,"category":"<earnings|guidance|m&a|analyst|regulatory|legal|security|product|partnership|management|capital|index|sector|market_chatter|other>","duplicate":true|false}]}

about_company: false if the headline is about a different entity sharing the name/ticker (e.g. ICE the US immigration agency vs Intercontinental Exchange), or the company is only a passing mention.
score:
 5 = market-moving and company-specific: earnings, guidance change, M&A, major contract, regulatory/government action, CEO/CFO change, major lawsuit or fine, breach or exploited vulnerability in the company's own products, index inclusion/exclusion.
 4 = notable: rating or target change by a major bank, significant product launch, strategic partnership, buyback/dividend change, large layoffs, capex plans.
 3 = useful context: industry development clearly affecting the company, substantive executive commentary.
 2 = low value: stock-move recap with no new cause, technical analysis, generic market wrap, opinion or listicle.
 1 = noise: clickbait, "should you buy", price predictions, promotional content, or not about this company.
duplicate: true if it reports the same event as a RECENT headline for that company, or as an earlier item in this list (same news, another outlet). A genuinely new development is not a duplicate.
Return JSON only."""


# ---------------------------------------------------------------------------
# Crypto (same scheme as the site: PBKDF2-SHA256 -> AES-256-GCM)
# ---------------------------------------------------------------------------
def derive_key(password: str, salt_b64: str, iterations: int) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), base64.b64decode(salt_b64), iterations, dklen=32)


def encrypt(key: bytes, text: str) -> dict:
    iv = secrets.token_bytes(12)
    return {"iv": base64.b64encode(iv).decode(),
            "ct": base64.b64encode(AESGCM(key).encrypt(iv, text.encode("utf-8"), None)).decode()}


def decrypt(key: bytes, obj: dict) -> str:
    return AESGCM(key).decrypt(base64.b64decode(obj["iv"]), base64.b64decode(obj["ct"]), None).decode("utf-8")


# ---------------------------------------------------------------------------
# Collection
# ---------------------------------------------------------------------------
class Scan:
    def __init__(self, seen: Dict[str, str]):
        self.seen = seen
        self.items: List[dict] = []
        self.errors = 0

    def is_new(self, ticker: str, key: str) -> bool:
        h = hashlib.sha256(f"{ticker}:{key}".encode("utf-8")).hexdigest()
        if h in self.seen:
            return False
        self.seen[h] = datetime.now(timezone.utc).isoformat()
        return True

    def add(self, ticker, kind, source, headline, summary, url):
        summary = " ".join((summary or "").split())
        if len(summary) > 180:
            summary = summary[:177] + "..."
        if summary.lower() == headline.lower():
            summary = ""
        self.items.append({"ticker": ticker, "kind": kind, "source": source, "headline": headline,
                           "summary": summary, "url": url})

    def sec(self, ticker: str, cik: str) -> None:
        if not cik:
            return
        try:
            r = requests.get(f"https://data.sec.gov/submissions/CIK{cik.zfill(10)}.json", headers=SEC_HEADERS, timeout=15)
            if r.status_code != 200:
                self.errors += 1
                return
            rec = r.json().get("filings", {}).get("recent", {})
            forms, dates = rec.get("form", []), rec.get("filingDate", [])
            accs, items, docs = rec.get("accessionNumber", []), rec.get("items", []), rec.get("primaryDocument", [])
            cutoff = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
            watched = {"8-K", "6-K", "10-Q", "10-K", "20-F", "SC 13D", "SC 13G"}
            for i in range(min(5, len(forms))):
                if dates[i] < cutoff or forms[i] not in watched:
                    continue
                acc = accs[i]
                if not self.is_new(ticker, f"sec:{acc}"):
                    continue
                raw = items[i] if i < len(items) else ""
                desc = (raw if isinstance(raw, str) else ", ".join(raw)) or "דיווח מיידי"
                url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/{docs[i]}"
                self.add(ticker, "sec", "SEC EDGAR", f"SEC Filing {forms[i]} ({dates[i]})", f"פריטי דיווח: {desc}", url)
        except (requests.RequestException, ValueError):
            self.errors += 1

    def finnhub(self, ticker: str) -> None:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        yday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
        try:
            r = requests.get("https://finnhub.io/api/v1/company-news", timeout=15, params={
                "symbol": ticker, "from": yday, "to": today, "token": FINNHUB_API_KEY})
            if r.status_code != 200:
                self.errors += 1
                return
            for art in r.json()[:5]:
                head = (art.get("headline") or "").strip()
                aid = str(art.get("id") or art.get("url") or head)
                if head and self.is_new(ticker, f"fh:{aid}"):
                    self.add(ticker, "news", art.get("source") or "News", head, art.get("summary") or "", art.get("url") or "")
        except (requests.RequestException, ValueError):
            self.errors += 1

    def rss(self, ticker: str, name: str) -> None:
        q = urllib.parse.quote(f'"{name}" OR "{ticker} stock" when:1d')
        feed = feedparser.parse(f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en")
        if getattr(feed, "bozo", 0) and not feed.entries:
            self.errors += 1
        for e in feed.entries[:3]:
            title, link = e.get("title", "").strip(), e.get("link", "")
            if title and self.is_new(ticker, f"rss:{e.get('id') or link or title}"):
                self.add(ticker, "news", "News Wire", title, f"פורסם: {e.get('published', '')}", link)


# ---------------------------------------------------------------------------
# AI filter (one batched call per chunk; OpenAI-compatible endpoint)
# ---------------------------------------------------------------------------
def _norm(t: str) -> str:
    t = re.sub(r"\s+-\s+[^-]{2,60}$", "", t or "")
    return re.sub(r"[^a-z0-9 ]", "", t.lower()).strip()


def _parse_json(text: str) -> Optional[dict]:
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except ValueError:
        return None


def ai_call(user_msg: str) -> Optional[dict]:
    body = {"model": AI_MODEL, "temperature": 0, "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user_msg}]}
    for attempt in range(3):
        try:
            r = requests.post(f"{AI_BASE_URL}/chat/completions", timeout=90,
                              headers={"Authorization": f"Bearer {AI_API_KEY}"}, json=body)
        except requests.RequestException as exc:
            print(f"AI: network error ({type(exc).__name__})")
            time.sleep(5)
            continue
        if r.status_code == 429:
            print("AI: rate limited, waiting")
            time.sleep(20 * (attempt + 1))
            continue
        if r.status_code == 400 and "response_format" in body:
            body.pop("response_format")  # some providers do not support JSON mode
            continue
        if r.status_code != 200:
            print(f"AI: HTTP {r.status_code}")
            return None
        try:
            return _parse_json(r.json()["choices"][0]["message"]["content"])
        except (KeyError, IndexError, ValueError):
            print("AI: unreadable response")
            return None
    return None


def classify(items: List[dict], recent: Dict[str, List[str]]) -> Dict[str, object]:
    """Sets score/category/keep on each news item. Returns stats for the site's status line."""
    pending = []
    for it in items:
        if it["kind"] == "sec":
            it.update(ai_score=5, ai_category="filing", ai_keep=1)
            continue
        low = f"{it['headline']} {it['source']}".lower()
        if any(re.search(p, low) for p in JUNK_PATTERNS) or any(s in low for s in JUNK_SOURCES):
            it.update(ai_score=1, ai_category="market_chatter", ai_keep=0)
            continue
        if _norm(it["headline"]) in {_norm(h) for h in recent.get(it["ticker"], [])}:
            it.update(ai_score=1, ai_category="duplicate", ai_keep=0)
            continue
        pending.append(it)

    if not AI_API_KEY:
        for it in pending:
            it.update(ai_score=None, ai_category=None, ai_keep=1)
        return {"ai_ok": False, "ai_label": "ללא מפתח AI"}

    ok_any, failed = False, 0
    for start in range(0, len(pending), 15):
        chunk = pending[start:start + 15]
        tickers = sorted({it["ticker"] for it in chunk})
        lines = [f"[{n}] Company: {WATCHLIST[it['ticker']]['name']} ({it['ticker']}) | Headline: {it['headline']} | Source: {it['source']}"
                 for n, it in enumerate(chunk)]
        rec = [f"{t}: " + " || ".join(recent.get(t, [])[:6]) for t in tickers if recent.get(t)]
        user = "ITEMS:\n" + "\n".join(lines) + "\n\nRECENT headlines already shown:\n" + ("\n".join(rec) or "(none)")
        out = ai_call(user)
        results = {}
        if out and isinstance(out.get("results"), list):
            ok_any = True
            for r in out["results"]:
                try:
                    results[int(r.get("i"))] = r
                except (TypeError, ValueError):
                    pass
        else:
            failed += 1
        for n, it in enumerate(chunk):
            r = results.get(n)
            if r is None:
                it.update(ai_score=None, ai_category=None, ai_keep=1)  # never lose news because the AI failed
                continue
            try:
                score = max(1, min(5, int(r.get("score", 3))))
            except (TypeError, ValueError):
                score = 3
            cat = str(r.get("category", "other")).lower().strip()
            cat = cat if cat in CATEGORY_HE else "other"
            about = r.get("about_company", True) not in (False, "false", 0)
            dup = r.get("duplicate", False) in (True, "true", 1)
            if not about:
                score, cat = 1, "off_topic"
            keep = about and score >= AI_MIN_SCORE and (not dup or score >= 5)
            if dup and not keep and about:
                cat = "duplicate"
            it.update(ai_score=score, ai_category=cat, ai_keep=1 if keep else 0)
        if start + 15 < len(pending):
            time.sleep(13)  # free tiers allow only a few requests per minute
    label = AI_MODEL if (ok_any or not pending) else f"{AI_MODEL} · לא הגיב"
    return {"ai_ok": ok_any or not pending, "ai_label": label, "ai_failed_chunks": failed}


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--prev", type=Path, default=ROOT / "prev")
    ap.add_argument("--out", type=Path, default=ROOT / "out")
    ap.add_argument("--site", type=Path, default=ROOT / "site")
    ap.add_argument("--delay", type=float, default=0.5)
    args = ap.parse_args()

    if not PASSWORD:
        sys.exit("DESK_PASSWORD secret is missing (Settings > Secrets and variables > Actions).")

    crypto = json.loads((args.site / "crypto.json").read_text())
    key = derive_key(PASSWORD, crypto["salt"], crypto["iter"])

    # previous state
    alerts: List[dict] = []
    prev_meta: dict = {}
    prev_alerts = args.prev / "alerts.enc"
    if prev_alerts.exists():
        try:
            payload = json.loads(decrypt(key, json.loads(prev_alerts.read_text())))
            alerts, prev_meta = payload.get("alerts", []), payload.get("meta", {})
        except (InvalidTag, ValueError, KeyError):
            print("Previous alerts could not be decrypted (password or salt changed) - starting fresh.")
    seen: Dict[str, str] = {}
    if (args.prev / "state.json").exists():
        try:
            seen = json.loads((args.prev / "state.json").read_text()).get("seen", {})
        except ValueError:
            pass
    first_run = not seen

    # scan
    scan = Scan(seen)
    t0 = time.time()
    for ticker, meta in WATCHLIST.items():
        try:
            scan.sec(ticker, meta.get("cik", ""))
            if FINNHUB_API_KEY:
                scan.finnhub(ticker)
            else:
                scan.rss(ticker, meta["name"])
        except Exception as exc:  # noqa: BLE001
            scan.errors += 1
            print(f"collector error: {type(exc).__name__}")
        time.sleep(args.delay)

    # classify
    since = (datetime.now(timezone.utc) - timedelta(hours=36)).isoformat()
    recent: Dict[str, List[str]] = {}
    for a in reversed(alerts):
        if a.get("kind") == "news" and a.get("ai_keep", 1) != 0 and a["created_at"] >= since:
            recent.setdefault(a["ticker"], []).append(a["headline"])
    ai_stats = classify(scan.items, recent)

    # merge + prune
    now = datetime.now(timezone.utc).isoformat()
    next_id = max((a["id"] for a in alerts), default=0) + 1
    kept = 0
    for it in scan.items:
        it.update(id=next_id, created_at=now, category_he=CATEGORY_HE.get(it.get("ai_category") or "", ""))
        next_id += 1
        alerts.append(it)
        kept += 1 if it.get("ai_keep", 1) else 0
    cutoff = (datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)).isoformat()
    alerts = [a for a in alerts if a["created_at"] >= cutoff][-MAX_ALERTS:]
    seen_cut = (datetime.now(timezone.utc) - timedelta(days=SEEN_DAYS)).isoformat()
    seen = {h: t for h, t in scan.seen.items() if t >= seen_cut}

    meta = {
        "last_run": now, "repo": os.environ.get("GITHUB_REPOSITORY", ""),
        "runs": int(prev_meta.get("runs", 0)) + 1, "source_errors": scan.errors,
        "scan_seconds": round(time.time() - t0), **ai_stats,
    }

    # webhook (only what passed the filter; skipped on the very first run to avoid a flood)
    if WEBHOOK_URL and not first_run:
        for it in scan.items:
            if it.get("ai_keep", 1):
                text = f"[{it['ticker']}] {it['headline']}" + (f"\n{it['url']}" if it.get("url") else "")
                try:
                    requests.post(WEBHOOK_URL, json={"text": text}, timeout=10)
                except requests.RequestException:
                    pass

    # write the new site
    if args.out.exists():
        shutil.rmtree(args.out)
    shutil.copytree(args.site, args.out)
    (args.out / "alerts.enc").write_text(json.dumps(encrypt(key, json.dumps({"meta": meta, "alerts": alerts}, ensure_ascii=False))))
    (args.out / "state.json").write_text(json.dumps({"seen": seen}))
    if os.environ.get("PAGES_CNAME"):
        (args.out / "CNAME").write_text(os.environ["PAGES_CNAME"].strip() + "\n")

    # counts only - no headlines in public logs
    print(f"new items: {len(scan.items)}, shown: {kept}, filtered: {len(scan.items) - kept}, "
          f"source errors: {scan.errors}, AI ok: {ai_stats.get('ai_ok')}, total stored: {len(alerts)}")


if __name__ == "__main__":
    main()
