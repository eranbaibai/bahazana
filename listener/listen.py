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
  AI_MIN_SCORE      optional  - 1-5, default 4 (only valuable news)
  FINNHUB_API_KEY, SEC_USER_AGENT, ALERT_WEBHOOK_URL  optional
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse
import base64
import calendar
import hashlib
import html as htmllib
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

try:
    import topics  # the macro and region chats
except ImportError:  # topics.py was not uploaded: the stock chats go on without it
    from types import SimpleNamespace
    topics = SimpleNamespace(CATEGORY_HE={}, is_topic=lambda t: str(t or "").startswith("@"), label=str, run=lambda *a, **k: ([], {}))
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ROOT = Path(__file__).resolve().parent.parent

MAX_WATCHLIST = 80  # Google News is asked once per stock per scan; far beyond this it starts refusing


def _sec_ticker_map() -> Dict[str, dict]:
    r = requests.get("https://www.sec.gov/files/company_tickers.json", headers=SEC_HEADERS, timeout=30)
    r.raise_for_status()
    return {str(v.get("ticker", "")).upper(): {"cik": str(v.get("cik_str", "")).zfill(10), "title": v.get("title", "")}
            for v in r.json().values()}


def apply_watchlist_edits(raw: str, cik_cache: Dict[str, str]) -> dict:
    """Stocks added or removed in the app (the WATCHLIST_EDITS variable) on top of the WATCHLIST secret.
    An added stock gets its SEC number looked up once, news from Google News, and releases from the newswires."""
    try:
        edits = json.loads(raw or "{}")
    except ValueError:
        return {"added": [], "removed": [], "error": "unreadable"}
    adds = edits.get("add") or {} if isinstance(edits, dict) else {}
    removes = edits.get("remove") or {} if isinstance(edits, dict) else {}
    added, removed = [], []
    for t in list(removes):
        t = str(t).upper()
        if t in WATCHLIST and t not in adds:
            del WATCHLIST[t]
            removed.append(t)
    need = [str(t).upper() for t in adds if str(t).upper() not in WATCHLIST and str(t).upper() not in cik_cache
            and re.match(r"^[A-Z][A-Z0-9.\-]{0,9}$", str(t).upper())]
    if need:
        try:
            sec = _sec_ticker_map()
        except Exception as exc:  # noqa: BLE001 - without the SEC map the stock is still followed, just without filings
            print(f"sec ticker map error: {type(exc).__name__}")
            sec = None
        if sec is not None:
            for t in need:
                cik_cache[t] = (sec.get(t) or sec.get(t.replace(".", "-")) or {}).get("cik", "")
    for t, info in adds.items():
        t = str(t).upper()
        name = " ".join(str((info or {}).get("name") or t).split())[:60]
        if not re.match(r"^[A-Z][A-Z0-9.\-]{0,9}$", t) or t in WATCHLIST or len(WATCHLIST) >= MAX_WATCHLIST:
            continue
        WATCHLIST[t] = {"name": name, "cik": cik_cache.get(t, ""), "sources": ["wire:" + name.replace(" ", "_")], "added": True}
        added.append(t)
    return {"added": added, "removed": removed}


def _load_watchlist() -> Dict[str, Dict[str, str]]:
    """The watchlist is private, so it is not written in the code. It comes from the WATCHLIST secret in GitHub
    (or, for a local run, from listener/watchlist.txt, which is never uploaded): one company per line,
    TICKER | Company name | SEC CIK | official sources
    The CIK may be empty for companies that do not file with the SEC. Official sources are optional, separated by
    spaces: rss:<feed address>, ir:<investor-relations site, its feed is found automatically>,
    page:<news page address>#<path that every release link starts with, optional>,
    wire:<Company_Name>[~<name as written in headlines>] (releases the company put out through the newswires,
    found with Google News; only headlines that carry the company's name count),
    yt:@handle or yt:<channel id> (the company's own YouTube channel, when the automatic lookup misses it),
    aka:<Other_Name> (another name the company goes by in video titles, e.g. a brand)."""
    text = os.environ.get("WATCHLIST") or ""
    local = Path(__file__).resolve().parent / "watchlist.txt"
    if not text.strip() and local.exists():
        text = local.read_text(encoding="utf-8")
    out: Dict[str, Dict[str, str]] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [x.strip() for x in line.split("|")]
        if len(parts) < 2 or not parts[0] or not parts[1]:
            continue
        cik = parts[2] if len(parts) > 2 else ""
        sources = re.split(r"[\s;]+", parts[3]) if len(parts) > 3 else []
        out[parts[0].upper()] = {"name": parts[1], "cik": cik.zfill(10) if cik.isdigit() else "",
                                 "sources": [x for x in sources if re.match(r"^((rss|ir|page):https?://|wire:\S+|aka:\S+|yt:(@[\w.\-]+|UC[\w\-]{22})$)", x)]}
    return out


WATCHLIST: Dict[str, Dict[str, str]] = _load_watchlist()


def env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


PASSWORD = os.environ.get("DESK_PASSWORD", "")
FINNHUB_API_KEY = env("FINNHUB_API_KEY")
YOUTUBE_API_KEY = env("YOUTUBE_API_KEY")
WEBHOOK_URL = env("ALERT_WEBHOOK_URL")
AI_API_KEY = env("AI_API_KEY")
AI_BASE_URL = env("AI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai").rstrip("/")
AI_MODEL = env("AI_MODEL", "gemini-flash-lite-latest")
AI_MIN_SCORE = int(env("AI_MIN_SCORE", "4"))
MAX_NEWS_AGE_HOURS = int(env("MAX_NEWS_AGE_HOURS", "36"))  # older articles are never shown
PENDING_HOURS = 48  # news the AI could not rate yet waits this long for a retry, then is dropped
MAX_AI_CALLS_PER_RUN = 6  # at most ~60 items rated per scan; the rest wait for the next scan
QUOTA_RESET_UTC_HOUR = 8  # Gemini daily quotas reset at midnight Pacific time (08:00 UTC in winter)
AI_FALLBACK_MODEL = env("AI_FALLBACK_MODEL", "gemini-flash-latest")  # second model, its own free quota
AI_STATE = {"daily_quota": False, "rate_limited": False, "calls": 0, "exhausted": set(), "errors": [], "used": set()}
SEC_HEADERS = {
    "User-Agent": env("SEC_USER_AGENT", "Bahazana Watchlist/1.0 (contact@example.com)"),
    "Accept-Encoding": "gzip, deflate",
}
KEEP_DAYS = 14
MAX_ALERTS = 2500  # shown items come first; filtered ones only fill the room that is left
SEEN_DAYS = 10

CATEGORY_HE = {
    "filing": "דיווח רשמי", "earnings": "דוחות", "guidance": "תחזית", "m&a": "מיזוגים ורכישות",
    "analyst": "המלצת אנליסט", "regulatory": "רגולציה", "legal": "משפטי", "security": "אבטחת מידע",
    "product": "מוצר", "partnership": "שיתוף פעולה / חוזה", "management": "הנהלה",
    "capital": "הון, דיבידנד ורכישה עצמית", "index": "מדדים", "sector": "ענף ומאקרו",
    **topics.CATEGORY_HE,
    "market_chatter": "רעש שוק", "minor": "שולי", "off_topic": "לא קשור", "duplicate": "כפילות", "other": "אחר", "unscored": "לא דורג",
}

JUNK_PATTERNS = [
    r"\bprice prediction\b", r"\bstock forecast\b", r"\bprice forecast\b", r"\bshould you buy\b",
    r"\bis it time to buy\b", r"\bbetter buy\b", r"\btop \d+ stocks?\b", r"\bstocks? to buy\b",
    r"\bstocks? to watch\b", r"\bmillionaire\b", r"\bbuy and hold forever\b", r"\bunstoppable\b",
    r"\b(\d+|two|three|four|five) reasons to\b", r"\bdividend stocks? to\b",
]
# Page types that never carry company news. Each rule names a kind of page, never a topic: a data page is
# recognised only when it lists two statements together, so a real story about one statement still reaches the AI.
JUNK_PATTERNS += [
    r"income statement.{0,25}balance sheet", r"balance sheet.{0,25}cash flow",
    r"\bvaluation measures\b", r"\bfinancial statistics\b", r"\bkey statistics\b",
    r"stock price, news, quote", r"quote & history", r"\bhistorical data\b",
    r"\bprediction market\b", r"\btokenized stock\b", r"\bprice at \d+\s*(am|pm)\b",
    r"\bprice on \w+ \d+, \d{4}\b", r"\bto usd live price\b",
    r"\bhow far can\b", r"\bhow high can\b", r"\bstock a buy now\b", r"\bworth buying\b",
    r"\bgood investment\b", r"\bwill .{1,40} be paying a dividend\b", r"\bin 5 years\?", r"\bby 2030\?",
    r"\bwhat's next for\b",
    r"\b(eur|usd|gbp|chf) ?\d+[.,]\d+, (up|down) \d", r"\bvs xetra\b", r"\b52[- ]week (high|low)\b",
    r"\bmoving average\b", r"\baverage price target of\b",
    # shareholder law-firm advertising ("INVESTOR ALERT", "deadline reminder"), which floods the newswires
    r"\b(investor|shareholder|deadline|class action) (alert|reminder|notice)\b", r"\bshareholder rights law firm\b",
    r"\binvestors who (lost|suffered|purchased)\b", r"\bencourages? .{1,60} (investors|shareholders) (to|with)\b",
    r"\binvestigation on behalf of\b", r"\bsecurities (fraud )?class action (lawsuit )?(filed|deadline)\b",
    r"\b(rosen|pomerantz|faruqi|bragar eagel|levi & korsinsky|bronstein,? gewirtz|glancy prongay|kessler topaz|"
    r"robbins geller|schall law|johnson fistel|gross law firm|kirby mcinerney|rigrodsky|bernstein liebhard|portnoy law|"
    r"holzer & holzer|howard g\.? smith|frank r\.? cruz|khang & khang|block & leviton|edelson lechtzin|ademi|"
    r"brodsky & smith|monteverde|halper sadeh|kaskela|wohl & fruchter|levi korsinsky)\b",
]
# Machine-made pages and price chatter, taken from the real search results of 31 December 2026
JUNK_PATTERNS += [
    r"\bstock (under|out)performs\b.{0,60}\bcompetitors\b", r"\b(than|the) (the )?(broader|general|overall) market\b",
    r"\(tah\)", r"\beuronext:2", r"\bstock forecasts\b", r"\bstock quotes?\b", r"\blatest stock news\b",
    r"^form (3|4|5|144)\b", r"\bsec form (fwp|424b\d?|3|4|5|144)\b", r"\binsider sold shares\b", r"\bstock sold by\b",
    r"\blinked notes\b", r"\bnotes (tied|linked) to\b", r"^guarantor:", r"\bconsensus price target\b", r"\b12.month price target\b",
    r"\bnew (12|twelve)-month (high|low)\b", r"^\d+ etfs? (add|cut|sell)", r"\bholding history\b", r"\bdividend analysis\b",
    r"\bovervalued or undervalued\b", r"\b(undervalued|overvalued|too expensive)\b.{0,40}\?", r"\bthe investment case for\b",
    r"\b(19|20)\d\d .{3,40} for sale \(", r"\(rating (up|down)grade\)", r"\blive score\b", r"^prediction:", r"\bwhat you should know\b",
    r"\boptions spot-on\b", r"\bearnings warrant your attention\b",
    r"\bwhy (is|are) .{2,45} (stock|shares) .{0,25}\b(today|now|rallying|climbing|rising|falling|sliding)\b",
    r"\bwhy .{2,45} (stock|shares) (is|are|was|were) .{0,30}\b(today|(mon|tues|wednes|thurs|fri)day)\b",
]
JUNK_SOURCES = ["motley fool", "fool.com", "zacks", "investorplace", "247wallst", "24/7 wall st", "coincodex",
                "trefis", "robinhood", "tipranks"]

SYSTEM_PROMPT = """You are the news filter for a professional institutional equity investor who follows 45 large-cap stocks.
Only genuinely valuable, company-specific NEW information may reach the investor. When in doubt, reject.
Every company in the list is publicly traded TODAY, including recent listings (for example Anthropic, which went public in 2026). Your training data may say a company is private: ignore that. News about its shares, its stock-market debut, index inclusion, debt or equity raises is about the company and must be graded normally - never mark it off-topic or chatter for that reason.
An item whose Source is "הודעה רשמית" is the company's own press release: it is about the company by definition, so judge only how much it matters to an investor - a results release, guidance, a deal, a major contract or a CEO change scores high; marketing, sponsorships, awards, product tips, community and holiday posts score 1-2.
An item whose Source is "הודעה לעיתונות" is a press release from a newswire (PR Newswire, Business Wire, GlobeNewswire, Newsfile): it is usually the company's own announcement, but it can also be another firm's release that only mentions the company (a partner, a customer, an ETF on its shares) - set about_company to false for those unless the news genuinely changes something for the company.
An item whose Source is "SEC filing" is the company's own filing with the SEC; its Excerpt is the filing text. Rate it by what it actually discloses, exactly like news: results, guidance, a deal, a CEO/CFO change score high; routine notices (buyback transactions already announced, share-count or voting-rights updates, meeting notices, a prospectus supplement for an ordinary note issue, a director's routine share dealing) score 2. Its "he" must state the concrete subject with the key numbers in Hebrew - never just "the company filed a report". It is a duplicate only when a RECENT headline already reported the same facts.
An item whose Source starts with "YouTube" is a video; its headline is the video title and its Excerpt the video description. An interview in which the company's CEO, CFO, chairman or founder states something new (guidance, numbers, a deal, a plan, a clear position on a key issue) scores 4; the company's own earnings call, investor day or major launch event scores 4-5 by what is disclosed; a talk with no new information, a general market show segment, a reaction or explainer clip, a highlight reel or an advert scores 1-2.
A story that is old by its own wording - it reports a month, quarter or event clearly in the past relative to TODAY - is not news: score 1.
Repeating a story he was already told is the worst outcome of all: a miss costs him one headline, a repeat costs him trust.

THE TEST for a score of 4 or 5: the headline itself states a new, concrete fact, and an analyst covering this company would have to note it. If the fact is about another company, a whole industry, a building, a venue, a driver, a user or a customer, and this company is only named along the way, set about_company to false.
"Named in headline: NO" means the headline does not name the company. Then about_company is true only when the headline's subject is a product, unit or brand that belongs to it.
Low value whatever the wording: what a fund or a famous investor bought or sold, a commentator's view of the share, a small local contract, permit or property deal, crime involving the company's drivers, users or premises, and an analyst's view that comes without a new rating or price target.

You get numbered headlines, each tagged with the company it was found for, and RECENT headlines already delivered per company.
Return JSON only:
{"results":[{"i":<n>,"about_company":true|false,"score":1-5,"category":"<earnings|guidance|m&a|analyst|regulatory|legal|security|product|partnership|management|capital|index|sector|market_chatter|other>","duplicate":true|false,"he":"..."}]}

score:
 5 = market-moving new facts about the company: reported results or sales figures, guidance change, M&A or a major asset deal, major contract or order, government/regulatory/legal action, CEO or CFO change, big fine or lawsuit, breach or exploited flaw in its own products, major investment decision, index inclusion.
 4 = notable new fact: rating or price-target change by a major bank, significant product launch, strategic partnership, buyback or dividend change, a large debt or equity raise, large layoffs, major customer won or lost, a large move in the company's own shares (about 5% or more) reported together with its concrete cause.
 3 = context only: industry news that clearly affects the company, an executive interview with some new information.
 2 = low value: share-price moves or streaks without a new cause ("shares rise 3%", "why X stock is up today", "outpaced the market"), technical analysis, quote or data pages, rankings and comparisons, valuation opinion, previews, explainers, sponsorship, sports or entertainment content, the company appearing in a list.
 1 = noise or not about this company: clickbait, "should you buy", "can X rally 50%", price predictions, promotional text, a different entity with the same name, a passing mention (e.g. a bank named only as lender to another firm, or only as the analyst rating ANOTHER company; a company only named through an employee or former executive).
legal and regulatory items are graded by what is at stake for THIS company, never by the words "lawsuit", "sued", "probe" or "antitrust":
 5 = a government acts against the business itself: it moves to break the company up, to block a major acquisition, or to ban or restrict a core product; criminal charges against the company or its CEO or CFO; an SEC or DOJ action over its accounting; a ruling, fine or settlement worth at least about 1% of the company's annual revenue.
 4 = the final outcome (verdict, ruling or settlement) of a case the market was already watching closely, with an amount in the hundreds of millions for a company where that is clearly significant; a national or EU regulator opening a formal case that seeks remedies against a core product.
 2 = every other legal item, however it is phrased: private class actions and the filing of any lawsuit; dismissals, appeals, motions, amended complaints and other procedural steps; suits by individuals, employees, drivers, customers, cities or a single state, unless the amount is material for the company; probes and investigations without charges; patent suits without a ban on a core product; fines and settlements that are small for the company's size.
 If the headline does not make clear that the matter meets 5 or 4, score it 2. For a large company, a fine of a few hundred million is usually 2.
management and personnel items are graded by seniority and signal, never by the word "appoints":
 5 = the CEO, CFO or chairman is appointed, resigns or is removed; any abrupt or unexplained exit of a top executive; an exit tied to an investigation, a restatement or a disagreement over accounting or strategy.
 4 = the head of a major reported business segment is appointed or leaves; a senior hire taken directly from a direct competitor into a strategic role; a newly created senior role that signals a change of direction.
 2 = every other personnel item, however it is phrased: VP-level and divisional appointments, country or regional managers, sales, marketing, HR and partner roles, board committee seats, promotions, advisers, obituaries.
 If the headline does not make clear that the role is one of those listed under 5 or 4, score it 2.
duplicate: judge by EVENT, not by wording. Set true whenever the item reports an event that a RECENT headline, or an earlier item in this list, already reported - even when the outlet, the angle or the wording differ, even when it adds a price tag, a figure, a quote, a reaction, an analyst's take or any further detail, and even when it is the fuller and better account. The investor has already been told; telling him again is worth nothing and is the single thing he complains about. Set false only when the new item changes the OUTCOME of that event - it was cancelled, reversed, blocked, repriced, re-awarded or settled - or when it is a plainly separate event.
he: only when score >= {MIN} and not duplicate - a short natural Hebrew headline (up to ~14 words); keep company names and tickers in English; numbers as digits. Otherwise "".
Return JSON only.""".replace("{MIN}", str(AI_MIN_SCORE))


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
def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.astimezone(timezone.utc).isoformat() if dt else None


RSS_TOP = 3               # the first results of each Google News search are always read
RSS_DEEP_PER_STOCK = 4    # further down the list: only headlines that name the company and report an event
RSS_DEEP_PER_SCAN = 20    # over all stocks, to protect the AI quota; what is left out is met again next scan
WIDE_COVERAGE = 3         # outlets with the same story make it worth rating even without an event word
EVENT_SEARCH_EVERY = 3    # scans between two event searches of the same stock
EVENT_QUERY = ('acquisition OR acquire OR earnings OR guidance OR "price target" OR lawsuit OR court OR ban OR antitrust OR regulator OR probe OR '
               'fine OR deal OR contract OR CEO OR CFO OR layoffs OR recall OR breach OR outage OR launch OR buyback OR billion')
DEEP_SKIP = re.compile(r"\b(present|participat\w+|speak|appear) (at|in)\b.{0,60}\bconference\b|\bholding history\b|\btokenized\b|"
                       r"\b(off|sale|deals?) (at|on) amazon\b|\$\d+ off\b|\bon sale\b", re.I)
# the name the press uses, where it differs from the company's own; general knowledge, not a list of what is followed
PRESS_NAMES = {"alphabet": "Google", "meta platforms": "Meta", "jpmorgan chase": "JPMorgan",
               "international business machines": "IBM", "petroleo brasileiro": "Petrobras",
               "taiwan semiconductor": "TSMC", "berkshire hathaway": "Berkshire", "procter & gamble": "P&G", "general motors": "GM"}
# a word that marks an event (deal, rating, results, legal, management...). It only decides whether the AI gets to
# rate a result from further down the list; it never decides what is shown.
EVENT_WORDS = re.compile(
    r"\b(acqui\w+|to buy|buys|merg\w+|takeover|stake|divest\w*|spin-?off|price target|target price|upgrad\w+|downgrad\w+|"
    r"initiat\w+|(cuts?|lowers?|raises?|lifts?|trims?|hikes?) .{0,40}\b(target|tp|rating|guidance|forecast|outlook|dividend|prices?)|"
    r"guidance|earnings|revenue|profit|results|contract|awarded|orders?|agreement|deal|partner\w*|"
    r"ceo|cfo|chairman|resign\w*|steps? down|appoint\w*|names? new|layoffs?|job cuts|restructur\w+|"
    r"lawsuit|sues?|sued|probe|investigat\w+|antitrust|ftc|doj|sec|fda|settle\w*|fine[ds]?|ruling|court|bans?|banned|"
    r"export|tariffs?|recall\w*|breach|hack\w*|outage|strikes?|halts?|blocks?|limits?|curbs?|guardrails|suspend\w*|approv\w+|reject\w*|"
    r"buyback|repurchase|dividend|offering|bonds?|notes|ipo|index|invest\w*|billion|launch\w*)\b", re.I)


def _date_problem(dt: Optional[datetime]) -> Optional[str]:
    """None when the publication time is trustworthy and recent; otherwise why the item is skipped."""
    if dt is None:
        return "no_date"
    now = datetime.now(timezone.utc)
    if dt > now + timedelta(hours=2):
        return "future_date"
    if dt < now - timedelta(hours=MAX_NEWS_AGE_HOURS):
        return "too_old"
    return None


# a date written in the headline or the article address that is older than the window gives an old story away,
# even when the feed stamped it as new
_MONTHS = {m.lower(): i for i, m in enumerate(calendar.month_name) if m}
_MONTHS.update({m.lower(): i for i, m in enumerate(calendar.month_abbr) if m})


def _stated_date_too_old(text: str) -> bool:
    now = datetime.now(timezone.utc)
    found = []
    for y, mo, d in re.findall(r"(20\d\d)[/-](\d{1,2})[/-](\d{1,2})", text):
        found.append((int(y), int(mo), int(d)))
    for mon, d, y in re.findall(r"\b([A-Za-z]{3,9})\.? (\d{1,2}),? (20\d\d)\b", text):
        if mon.lower() in _MONTHS:
            found.append((int(y), _MONTHS[mon.lower()], int(d)))
    for d, mon, y in re.findall(r"\b(\d{1,2}) ([A-Za-z]{3,9})\.?,? (20\d\d)\b", text):
        if mon.lower() in _MONTHS:
            found.append((int(y), _MONTHS[mon.lower()], int(d)))
    for d, mo, y in re.findall(r"\b(\d{1,2})\.(\d{1,2})\.(20\d\d)\b", text):
        found.append((int(y), int(mo), int(d)))
    for y, mo, d in found:
        try:
            when = datetime(y, mo, d, tzinfo=timezone.utc)
        except ValueError:
            continue
        if when < now - timedelta(days=3):
            return True
    return False


# ---------------------------------------------------------------- official company sources
OFFICIAL_SOURCE = "הודעה רשמית"
WIRE_SOURCE = "הודעה לעיתונות"
WIRE_SITES = ("prnewswire.com", "businesswire.com", "globenewswire.com", "newsfilecorp.com")
BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/rss+xml,application/atom+xml,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
FEED_FAILS_BEFORE_REDETECT = 3
PAGE_MIN_TITLE = 25


class _LinkReader(HTMLParser):
    """Collects <a href> links with their visible text, and <link rel=alternate> feed addresses."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links: List[tuple] = []
        self.feeds: List[str] = []
        self._href: Optional[str] = None
        self._label = ""
        self._text: List[str] = []

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if tag == "link" and "alternate" in a.get("rel", "").lower() and \
                any(t in a.get("type", "") for t in ("rss", "atom")) and a.get("href"):
            self.feeds.append(a["href"])
        if tag == "a" and a.get("href"):
            self._href, self._label, self._text = a["href"], a.get("title") or a.get("aria-label") or "", []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._href is not None:
            text = " ".join(" ".join(self._text).split())
            self.links.append((self._href, text if len(text) >= len(self._label) else self._label))
            self._href = None


import threading
_TRACE = threading.local()


def _note_code(code: str) -> None:
    codes = getattr(_TRACE, "codes", None)
    if codes is not None:
        codes[code] = codes.get(code, 0) + 1


def _get(url: str) -> Optional[requests.Response]:
    try:
        r = requests.get(url, headers=BROWSER_HEADERS, timeout=15)
    except requests.Timeout:
        _note_code("timeout")
        return None
    except requests.RequestException as exc:
        _note_code(type(exc).__name__)
        return None
    _note_code(str(r.status_code))
    return r if r.status_code == 200 and r.content else None


def _feed_entries(url: str) -> Optional[list]:
    r = _get(url)
    if r is None:
        return None
    feed = feedparser.parse(r.content)
    return feed.entries if feed.entries else None


def _detect_feed(base: str) -> Optional[str]:
    """Finds the press-release feed of an investor-relations site: the fixed addresses of the common IR
    platforms first, then any feed the site itself advertises (one link deep)."""
    p = urlparse(base)
    root, here = f"{p.scheme}://{p.netloc}", base.rstrip("/")
    tried: List[str] = []

    def ok(url: str) -> bool:
        if url in tried or len(tried) >= 22:
            return False
        tried.append(url)
        return _feed_entries(url) is not None

    fixed = ["/rss/pressrelease.aspx", "/rss/news-releases.xml", "/news-releases/rss", "/news-releases/rss.xml",
             "/press-releases/rss", "/rss.xml", "/feed/"]
    for cand in [here + f for f in fixed] + [root + f for f in fixed]:
        if ok(cand):
            return cand
    skip = ("event", "presentation", "filing", "/sec", "webcast", "calendar")
    pages = [base]
    for depth in range(2):
        nxt: List[str] = []
        for page in pages[:3]:
            r = _get(page)
            if r is None:
                continue
            reader = _LinkReader()
            try:
                reader.feed(r.text)
            except Exception:  # noqa: BLE001 - a broken page is just skipped
                continue
            found = [urljoin(page, f) for f in reader.feeds]
            for href, text in reader.links:
                full, low = urljoin(page, href), f"{href} {text}".lower()
                if "rss" in low and not any(x in low for x in skip):
                    (found if ("press" in low or "news" in low or full.endswith((".xml", ".aspx"))) else nxt).append(full)
            found.sort(key=lambda u: 0 if "press" in u.lower() else 1)
            for cand in found:
                if ok(cand):
                    return cand
            nxt += [f for f in found if f not in tried]
        pages = nxt
    return None


def _slug_title(path: str) -> str:
    slug = [x for x in path.rstrip("/").split("/") if x][-1:] or [""]
    words = re.sub(r"\.(html?|aspx|pdf)$", "", slug[0]).replace("_", "-").split("-")
    words = [w for w in words if not (w.isdigit() and len(w) > 3)]
    return " ".join(words).strip().capitalize() if len(words) >= 4 else ""


def collect_official(ticker: str, spec: str, st: dict) -> dict:
    """Runs one official source. Returns what was found and the source's new state; touches nothing shared,
    so the sources can be fetched side by side."""
    kind, url = spec.split(":", 1)
    st = dict(st)
    out = {"ticker": ticker, "spec": spec, "entries": [], "state": st, "ok": False}
    _TRACE.codes = {}

    def why(reason: str) -> dict:
        codes = ", ".join(f"{k}x{v}" for k, v in sorted(_TRACE.codes.items()))
        st["why"] = f"{reason} [{codes}]" if codes else reason
        return out
    now = datetime.now(timezone.utc).isoformat()
    out["wire"] = False
    if kind in ("rss", "ir"):
        feed_url = url if kind == "rss" else st.get("feed")
        if kind == "ir" and not feed_url:
            feed_url = _detect_feed(url)
            if feed_url:
                st["feed"] = feed_url
        entries = _feed_entries(feed_url) if feed_url else None
        if entries is None:
            st["fails"] = int(st.get("fails", 0)) + 1
            if kind == "ir" and st["fails"] >= FEED_FAILS_BEFORE_REDETECT:
                st.pop("feed", None)
            return why("no feed found" if kind == "ir" and not feed_url else "feed unreadable")
        for e in entries[:12]:
            title, link = " ".join((e.get("title") or "").split()), e.get("link") or ""
            stamp = e.get("published_parsed") or e.get("updated_parsed")
            pub = datetime.fromtimestamp(calendar.timegm(stamp), tz=timezone.utc) if stamp else None
            if title:
                out["entries"].append({"key": f"off:{e.get('id') or link or title}", "title": title, "url": link,
                                       "published": pub, "page": False})
    else:  # page
        page_url, _, prefix = url.partition("#")
        r = _get(page_url)
        if r is None:
            st["fails"] = int(st.get("fails", 0)) + 1
            return why("page not loaded")
        reader = _LinkReader()
        try:
            reader.feed(r.text)
        except Exception:  # noqa: BLE001
            st["fails"] = int(st.get("fails", 0)) + 1
            return why("page unreadable")
        host = ".".join(urlparse(page_url).netloc.split(".")[-2:])
        seen_urls = set()
        for href, text in reader.links:
            full = urljoin(page_url, href).split("#")[0]
            u = urlparse(full)
            if not u.netloc.endswith(host) or full.rstrip("/") == page_url.rstrip("/") or full in seen_urls:
                continue
            if prefix and not u.path.startswith(prefix):
                continue
            title = text if PAGE_MIN_TITLE <= len(text) <= 300 else (_slug_title(u.path) if prefix else "")
            if not title:
                continue
            seen_urls.add(full)
            out["entries"].append({"key": f"page:{full}", "title": title, "url": full, "published": None, "page": True})
        if not out["entries"]:
            st["fails"] = int(st.get("fails", 0)) + 1
            same = [urlparse(urljoin(page_url, h)).path + f" ({len(t)})" for h, t in reader.links
                    if urlparse(urljoin(page_url, h)).netloc.endswith(host)]
            sample = " | ".join(sorted(set(same), key=lambda x: -int(x.rsplit("(", 1)[1][:-1]))[:6])
            return why(f"page loaded ({len(r.text)} bytes, {len(reader.links)} links) but none matched: {sample}")
    st["fails"], st["ok_at"], out["ok"] = 0, now, True
    st.pop("why", None)
    return out


WIRE_GROUP = 8


def _wire_member(ticker: str, spec: str) -> dict:
    raw = spec.split(":", 1)[1]
    name, _, alias = raw.partition("~")
    name, alias = name.replace("_", " ").strip(), (alias or name).replace("_", " ").strip()
    return {"ticker": ticker, "spec": spec, "name": name,
            "match": re.compile(r"(?<![A-Za-z])" + re.escape(alias) + r"(?![A-Za-z])", re.I if len(alias) >= 5 else 0)}


def collect_wire_group(members: List[dict], states: Dict[str, dict]) -> List[dict]:
    """One Google News search for several companies at once, limited to the newswires. A headline counts for a
    company only when it carries the company's name, which leaves out reports that merely mention it."""
    _TRACE.codes = {}
    names = " OR ".join(f'"{m["name"]}"' for m in members)
    query = f"({names}) (" + " OR ".join(f"site:{w}" for w in WIRE_SITES) + ") when:1d"
    url = "https://news.google.com/rss/search?" + requests.compat.urlencode(
        {"q": query, "hl": "en-US", "gl": "US", "ceid": "US:en"})
    r = _get(url)
    entries = (feedparser.parse(r.content).entries or []) if r is not None else None
    codes = ", ".join(f"{k}x{v}" for k, v in sorted(_TRACE.codes.items()))
    now = datetime.now(timezone.utc).isoformat()
    results = []
    for m in members:
        st = dict(states.get(m["spec"], {}))
        res = {"ticker": m["ticker"], "spec": m["spec"], "entries": [], "state": st, "ok": False, "wire": True}
        if entries is None:  # an empty answer is healthy; only a failed request is not
            st["fails"] = int(st.get("fails", 0)) + 1
            st["why"] = f"wire search failed [{codes}]"
        else:
            for e in entries:
                title = " ".join((e.get("title") or "").split())
                headline_only = re.sub(r"\s+-\s+[^-]{2,60}$", "", title)
                if not m["match"].search(headline_only):
                    continue
                stamp = e.get("published_parsed") or e.get("updated_parsed")
                pub = datetime.fromtimestamp(calendar.timegm(stamp), tz=timezone.utc) if stamp else None
                res["entries"].append({"key": f"off:{e.get('id') or e.get('link') or title}", "title": title,
                                       "url": e.get("link") or "", "published": pub, "page": False})
            st["fails"], st["ok_at"], res["ok"] = 0, now, True
            st.pop("why", None)
        results.append(res)
    return results


def seen_hash(ticker: str, key: str) -> str:
    return hashlib.sha256(f"{ticker}:{key}".encode("utf-8")).hexdigest()


class Scan:
    def __init__(self, seen: Dict[str, str]):
        self.seen = seen
        self.items: List[dict] = []
        self.errors = 0
        self.stale: Dict[str, int] = {}
        self.fh: Dict[str, int] = {}
        self.deep_total = 0
        self.last_run: Optional[datetime] = None
        self.round = 0
        self.sec_failed = 0
        self.news_failed: List[str] = []  # stocks whose Google News search was refused in this scan

    def _fh(self, key: str, n: int = 1) -> None:
        self.fh[key] = self.fh.get(key, 0) + n

    def _skip(self, why: str) -> None:
        self.stale[why] = self.stale.get(why, 0) + 1

    def is_new(self, ticker: str, key: str) -> bool:
        h = hashlib.sha256(f"{ticker}:{key}".encode("utf-8")).hexdigest()
        if h in self.seen:
            return False
        self.seen[h] = datetime.now(timezone.utc).isoformat()
        return True

    def add(self, ticker, kind, source, headline, summary, url, published=None):
        summary = " ".join((summary or "").split())
        if len(summary) > 180:
            summary = summary[:177] + "..."
        if summary.lower() == headline.lower():
            summary = ""
        self.items.append({"ticker": ticker, "kind": kind, "source": source, "headline": headline,
                           "summary": summary, "url": url, "published": _iso(published),
                           "first_seen": datetime.now(timezone.utc).isoformat()})

    def touch(self, ticker: str, key: str) -> bool:
        """Like is_new, but always refreshes the date, so a link that stays on a page is never forgotten
        (and so never shown again) when old entries are pruned."""
        h = hashlib.sha256(f"{ticker}:{key}".encode("utf-8")).hexdigest()
        new = h not in self.seen
        self.seen[h] = datetime.now(timezone.utc).isoformat()
        return new

    def official(self, sources_state: Dict[str, dict]) -> dict:
        jobs = [(t, spec) for t, m in WATCHLIST.items() for spec in m.get("sources", []) if not spec.startswith(("wire:", "yt:", "aka:"))]
        wires = [_wire_member(t, spec) for t, m in WATCHLIST.items() for spec in m.get("sources", []) if spec.startswith("wire:")]
        groups = [wires[i:i + WIRE_GROUP] for i in range(0, len(wires), WIRE_GROUP)]
        if not jobs and not groups:
            return {"total": 0}
        with ThreadPoolExecutor(max_workers=8) as pool:
            singles = pool.map(lambda j: collect_official(j[0], j[1], sources_state.get(j[1], {})), jobs)
            grouped = pool.map(lambda g: collect_wire_group(g, sources_state), groups)
            results = list(singles) + [r for rs in grouped for r in rs]
        new_items, broken = 0, []
        for res in results:
            sources_state[res["spec"]] = res["state"]
            if not res["ok"]:
                if int(res["state"].get("fails", 0)) >= 3:
                    broken.append(res["ticker"])
                continue
            seeded = res["state"].get("seeded", False)
            for e in res["entries"]:
                if e["page"]:
                    if self.touch(res["ticker"], e["key"]) and seeded:
                        new_items += 1
                        self.add(res["ticker"], "news", OFFICIAL_SOURCE, e["title"], "", e["url"],
                                 datetime.now(timezone.utc))
                        self.items[-1]["official"] = True
                    continue
                problem = _date_problem(e["published"]) or ("stated_old" if _stated_date_too_old(f"{e['title']} {e['url']}") else None)
                if problem:
                    self._skip(problem)
                    continue
                if self.is_new(res["ticker"], e["key"]):
                    new_items += 1
                    self.add(res["ticker"], "news", WIRE_SOURCE if res.get("wire") else OFFICIAL_SOURCE,
                             e["title"], "", e["url"], e["published"])
                    self.items[-1]["wire" if res.get("wire") else "official"] = True
            res["state"]["seeded"] = True
        ok = sum(1 for r in results if r["ok"])
        print(f"official sources: {ok}/{len(results)} answered, {new_items} new")
        problems = {r["spec"].split(":", 1)[0] + " " + r["ticker"]: r["state"].get("why", "") for r in results if not r["ok"]}
        return {"total": len(results), "ok": ok, "broken": sorted(set(broken)), "new": new_items, "problems": problems}

    def sec(self, ticker: str, cik: str) -> None:
        if not cik:
            return
        try:
            r = requests.get(f"https://data.sec.gov/submissions/CIK{cik.zfill(10)}.json", headers=SEC_HEADERS, timeout=15)
            if r.status_code != 200:
                self.errors += 1
                self.sec_failed += 1
                return
            rec = r.json().get("filings", {}).get("recent", {})
            forms, dates = rec.get("form", []), rec.get("filingDate", [])
            accs, items, docs = rec.get("accessionNumber", []), rec.get("items", []), rec.get("primaryDocument", [])
            accepted = rec.get("acceptanceDateTime", [])
            cutoff = (datetime.now(timezone.utc) - timedelta(days=4)).strftime("%Y-%m-%d")  # a long weekend without scans is still covered
            watched = {"8-K", "6-K", "10-Q", "10-K", "20-F", "SC 13D", "SC 13G", "SCHEDULE 13D", "SCHEDULE 13G", "8-K/A", "SC TO-T", "SC 14D9"}
            for i in range(min(100, len(forms))):  # a bank files dozens of notes a day, which would push an 8-K out of a short window
                if dates[i] < cutoff or forms[i] not in watched:
                    continue
                acc = accs[i]
                if not self.is_new(ticker, f"sec:{acc}"):
                    continue
                raw = items[i] if i < len(items) else ""
                desc = (raw if isinstance(raw, str) else ", ".join(raw)) or "דיווח מיידי"
                url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/{docs[i]}"
                score, he = sec_rate(forms[i], desc)
                excerpt = sec_excerpt(cik, acc, docs[i], forms[i]) if forms[i] in ("8-K", "6-K", "8-K/A", "SC TO-T", "SC 14D9") else ""
                try:
                    pub = datetime.fromisoformat((accepted[i] if i < len(accepted) else "").replace("Z", "+00:00"))
                    pub = pub if pub.tzinfo else pub.replace(tzinfo=timezone.utc)
                except (ValueError, TypeError):
                    pub = datetime.strptime(dates[i], "%Y-%m-%d").replace(tzinfo=timezone.utc)
                self.add(ticker, "sec", "SEC EDGAR", f"SEC Filing {forms[i]} ({dates[i]})", he, url, pub)
                self.items[-1].update(he=he, sec_score=score, sec_items=desc)
                if excerpt:
                    self.items[-1]["excerpt"] = excerpt
        except (requests.RequestException, ValueError):
            self.errors += 1
            self.sec_failed += 1

    def finnhub(self, ticker: str) -> None:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        yday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
        try:
            r = requests.get("https://finnhub.io/api/v1/company-news", timeout=15, params={
                "symbol": ticker, "from": yday, "to": today, "token": FINNHUB_API_KEY})
            self._fh(f"http_{r.status_code}")
            if r.status_code != 200:
                self.errors += 1
                return
            seed = self.touch(ticker, "fh:__seeded__")  # first run for this ticker: remember, do not flood (touch: never expires)
            arts = r.json() if isinstance(r.json(), list) else []
            self._fh("articles", len(arts))
            if seed:
                self._fh("seeded_tickers")
            last = self.last_run.timestamp() - 3600 if self.last_run else 0
            newer = [a for a in arts[15:] if last and str(a.get("datetime") or "").isdigit() and int(a["datetime"]) >= last]
            for art in arts[:15] + newer[:60]:
                head = (art.get("headline") or "").strip()
                aid = str(art.get("id") or art.get("url") or head)
                try:
                    pub = datetime.fromtimestamp(int(art.get("datetime")), tz=timezone.utc)
                except (TypeError, ValueError, OSError):
                    pub = None
                problem = _date_problem(pub) or ("stated_old" if _stated_date_too_old(f"{head} {art.get('url') or ''}") else None)
                if problem:
                    self._skip(problem)
                    continue
                if head and self.is_new(ticker, f"fh:{aid}") and not seed:
                    self._fh("added")
                    self.add(ticker, "news", art.get("source") or "News", head, art.get("summary") or "",
                             art.get("url") or "", pub)
                    summ = " ".join(str(art.get("summary") or "").split())
                    if len(summ) >= 60:
                        self.items[-1]["fh_summary"] = summ[:ARTICLE_CHARS]
        except (requests.RequestException, ValueError) as exc:
            self._fh(type(exc).__name__)
            self.errors += 1

    def _gnews(self, query: str) -> Optional[list]:
        """Results of one Google News search; None when it was refused (an empty answer is fine for a quiet stock)."""
        url = "https://news.google.com/rss/search?" + urllib.parse.urlencode({"q": query, "hl": "en-US", "gl": "US", "ceid": "US:en"})
        r = _get(url)
        if r is None:
            time.sleep(3)
            r = _get(url)
        return feedparser.parse(r.content).entries if r is not None else None

    def rss(self, ticker: str, name: str) -> None:
        # a name of one or two letters matches people and places, so such a stock is searched only together with the word "stock"
        entries = self._gnews(f'"{ticker} stock" when:1d' if len(name) <= 2 else f'"{name}" OR "{ticker} stock" when:1d')
        if entries is None:
            self.errors += 1
            self.news_failed.append(ticker)
            return
        # A second search, by the short name the press uses, for events only. Needed where the first one overflows
        # (Google returns 100 at most) or where headlines use another name ("Google" and not "Alphabet"). About every 45 minutes.
        short = [n for n in _short_names(ticker, name) if n.lower() != name.lower()]
        if (short or len(entries) >= 95) and (self.round + list(WATCHLIST).index(ticker)) % EVENT_SEARCH_EVERY == 0:
            who = " OR ".join(f'intitle:"{n}"' for n in (short or [name]))
            ids = {e.get("id") for e in entries}
            entries = entries[:100] + [e for e in self._gnews(f"({who}) ({EVENT_QUERY}) when:1d") or [] if e.get("id") not in ids]
        names = _title_names(ticker, name)
        bodies = [_words(e.get("title", ""), _words(name)) for e in entries]
        deep: List[str] = []
        for n, e in enumerate(entries):
            title, link = e.get("title", "").strip(), e.get("link", "")
            if n >= RSS_TOP:
                if len(deep) >= RSS_DEEP_PER_STOCK or self.deep_total >= RSS_DEEP_PER_SCAN:
                    break
                head = re.sub(r"\s+-\s+[^-]{2,60}$", "", title)
                if not names.search(head) or _is_junk({"headline": title, "source": ""}) or DEEP_SKIP.search(head) or \
                        _rates_another(names, head):
                    continue
                # an event by its wording, or a story that several outlets carry whatever its wording is
                if not EVENT_WORDS.search(head) and sum(1 for b in bodies if len(b) >= 3 and len(bodies[n]) >= 3 and
                                                        len(b & bodies[n]) / min(len(b), len(bodies[n])) >= 0.6) < WIDE_COVERAGE:
                    continue
                if _near_dup(title, deep, name, 0.6):
                    continue
            st = e.get("published_parsed") or e.get("updated_parsed")
            pub = datetime.fromtimestamp(calendar.timegm(st), tz=timezone.utc) if st else None
            problem = _date_problem(pub) or ("stated_old" if _stated_date_too_old(f"{title} {link}") else None)
            if problem:
                if n < RSS_TOP:
                    self._skip(problem)
                continue
            if title and self.is_new(ticker, f"rss:{e.get('id') or link or title}"):
                self.add(ticker, "news", "News Wire", title, "", link, pub)
                if n >= RSS_TOP:
                    deep.append(title)
                    self.deep_total += 1


def _title_names(ticker: str, name: str) -> "re.Pattern":
    """How a company is written in a headline: its short name, its aliases, or its ticker in capitals."""
    from youtube import names_for
    names = names_for(ticker, WATCHLIST.get(ticker) or {"name": name})
    # a short name is also an ordinary word ("meta", "arm"): it counts only when written with a capital
    alts = "|".join(re.escape(n) if len(n) <= 5 else f"(?i:{re.escape(n)})" for n in names) or re.escape(name)
    tick = rf"|(?<![A-Za-z0-9]){re.escape(ticker)}(?![A-Za-z0-9])" if len(ticker) >= 3 else ""
    return re.compile(rf"(?<![A-Za-z0-9])(?:{alts})(?![A-Za-z0-9]){tick}")


def _named(it: dict) -> bool:
    """Whether the headline itself (without the publisher at its end) names the company it was found for."""
    head = re.sub(r"\s+-\s+[^-]{2,60}$", "", it.get("headline") or "")
    return bool(_title_names(it["ticker"], WATCHLIST[it["ticker"]]["name"]).search(head))


def _short_names(ticker: str, name: str) -> List[str]:
    from youtube import names_for
    return sorted(names_for(ticker, WATCHLIST.get(ticker) or {"name": name}))


def _rates_another(names: "re.Pattern", head: str) -> bool:
    """A bank named only as the analyst: "JPMorgan raises price target for X"."""
    m = names.search(head)
    return bool(m) and bool(re.match(r"('s)?( \w+)? (raises?|cuts?|lowers?|lifts?|trims?|hikes?|upgrades?|downgrades?|initiates?|reiterates?|"
                                     r"maintains?|keeps?|sets?|adjusts?|starts?|resumes?)\b.{0,60}\b(target|rating|coverage|tp|pt|to (buy|neutral|overweight|underweight|hold|sell))\b",
                                     head[m.end():], re.I))


# ---------------------------------------------------------------------------
# AI filter (one batched call per chunk; OpenAI-compatible endpoint)
# ---------------------------------------------------------------------------
FORM_HE = {
    "8-K": "דיווח מיידי 8-K", "6-K": "דיווח מיידי 6-K (חברה זרה)", "10-Q": "דוח רבעוני 10-Q",
    "10-K": "דוח שנתי 10-K", "20-F": "דוח שנתי 20-F (חברה זרה)",
    "SC 13D": "דיווח החזקה מהותית 13D", "SC 13G": "דיווח החזקה מהותית 13G",
    "SCHEDULE 13D": "דיווח החזקה מהותית 13D", "SCHEDULE 13G": "דיווח החזקה מהותית 13G",
    "8-K/A": "תיקון לדיווח מיידי 8-K/A", "SC TO-T": "הצעת רכש SC TO-T", "SC 14D9": "עמדת החברה על הצעת רכש SC 14D9",
}
ITEM_HE = {
    "1.01": "הסכם מהותי", "1.02": "סיום הסכם מהותי", "1.03": "פשיטת רגל", "2.01": "השלמת רכישה או מכירה",
    "2.02": "תוצאות כספיות", "2.03": "התחייבות פיננסית חדשה", "2.05": "עלויות התייעלות", "2.06": "ירידת ערך",
    "3.01": "מחיקה מהמסחר", "3.02": "הנפקת מניות", "3.03": "שינוי בזכויות בעלי מניות", "4.01": "החלפת רואה חשבון",
    "5.02": "שינוי בהנהלה או בדירקטוריון", "5.03": "שינוי בתקנון", "5.07": "תוצאות הצבעת בעלי מניות",
    "7.01": "גילוי לציבור (Reg FD)", "8.01": "אירוע אחר", "9.01": "דוחות ונספחים",
}
SEC_HIGH = {"1.01", "1.02", "1.03", "2.01", "2.02", "2.05", "2.06", "3.01", "4.01", "5.02"}


SEC_BOILER = re.compile(
    r"(indicate by check mark|securities exchange act|commission file|form 20-f|form 40-f|pursuant to rule|"
    r"emerging growth|incorporation|i\.r\.s\. employer|address of principal|registrant's telephone|"
    r"title of each class|trading symbol|name of each exchange|check the appropriate box|former name)", re.I)


def _html_text(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style|head|ix:header)[^>]*>.*?</\1>", " ", raw)
    raw = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li|h\d|table)>", "\n", raw)
    txt = htmllib.unescape(re.sub(r"<[^>]+>", " ", raw))
    txt = re.sub(r"[ \t\xa0\u200b]+", " ", txt)
    return "\n".join(l.strip() for l in txt.splitlines() if l.strip())


def _filing_body(txt: str, form: str) -> str:
    """The part of a filing that says something: the Item sections of an 8-K, the content after a 6-K cover page."""
    if form in ("8-K", "8-K/A"):
        m = re.search(r"\bItem\s+[1-8]\.\d\d\b", txt, re.I)
        txt = txt[m.start():] if m else txt
    else:
        lines = txt.splitlines()
        last = max([n for n, l in enumerate(lines[:80]) if SEC_BOILER.search(l)] or [-1])
        txt = "\n".join(lines[last + 1:])
    txt = re.split(r"\n\s*SIGNATURES?\s*\n", txt, maxsplit=1, flags=re.I)[0]
    lines = [l for l in txt.splitlines() if not SEC_BOILER.search(l) and not re.fullmatch(r"[\W\d_]{0,4}|exhibit\s*(no\.?|number)?|description", l, re.I)]
    return " ".join(lines)


def sec_excerpt(cik: str, acc: str, primary: str, form: str, limit: int = 1600) -> str:
    """A short text excerpt of a filing: its main document and its first press-release exhibit (EX-99)."""
    base = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/"
    parts = []
    try:
        r = requests.get(base + primary, headers=SEC_HEADERS, timeout=15)
        if r.status_code == 200:
            parts.append(_filing_body(_html_text(r.text), form)[:900])
        time.sleep(0.15)
        r = requests.get(base + "index.json", headers=SEC_HEADERS, timeout=15)
        names = [it.get("name", "") for it in (r.json().get("directory", {}).get("item", []) if r.status_code == 200 else [])]
        ex = [n for n in names if re.search(r"(ex|dex)[-_]?99", n, re.I) and n.lower().endswith((".htm", ".html", ".txt"))]
        if ex:
            time.sleep(0.15)
            r = requests.get(base + sorted(ex)[0], headers=SEC_HEADERS, timeout=15)
            if r.status_code == 200:
                parts.append("EXHIBIT: " + " ".join(_html_text(r.text).splitlines())[:900])
    except (requests.RequestException, ValueError):
        pass
    text = " | ".join(p for p in parts if p.strip())
    return re.sub(r"\s+", " ", text)[:limit]


def sec_rate(form: str, items: str) -> tuple:
    """(score, hebrew title) for a filing, without AI."""
    codes = [c.strip() for c in re.split(r"[,\s]+", items or "") if re.match(r"^\d\.\d\d$", c.strip())]
    names = [ITEM_HE[c] for c in codes if c in ITEM_HE and c != "9.01"]
    title = FORM_HE.get(form, form) + (": " + ", ".join(names) if names else "")
    if form in ("10-Q", "10-K", "20-F", "SC 13D", "SCHEDULE 13D", "SC TO-T", "SC 14D9"):
        score = 5
    elif form in ("8-K", "8-K/A"):
        score = 5 if SEC_HIGH & set(codes) else (3 if set(codes) <= {"5.07", "9.01", "3.03", "5.03"} and codes else 4)
    elif form in ("SC 13G", "SCHEDULE 13G"):
        score = 3
    else:  # 6-K: foreign issuers file many routine ones
        score = 4
    return score, title


def _norm(t: str) -> str:
    t = re.sub(r"\s+-\s+[^-]{2,60}$", "", t or "")
    return re.sub(r"[^a-z0-9 ]", "", t.lower()).strip()


STOPWORDS = {
    "the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "with", "by", "at", "from", "as",
    "is", "are", "was", "were", "be", "its", "it", "his", "her", "their", "this", "that", "these",
    "after", "over", "amid", "into", "new", "now", "more", "than", "but", "not", "has", "have",
    "say", "said", "report", "reported", "stock", "stocks", "share", "shares", "inc", "corp", "plc",
    "ltd", "nyse", "nasdaq", "update", "updated", "exclusive", "breaking", "news", "com",
}


def _words(title: str, drop: set = frozenset()) -> set:
    """Content words of a headline, lightly stemmed, without the company's own name."""
    title = re.sub(r"\s+-\s+[^-]{2,60}$", "", title or "")
    out = set()
    for w in re.findall(r"[a-z0-9]+", title.lower()):
        if len(w) > 4 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        if len(w) < 3 or w in STOPWORDS or w in drop:
            continue
        out.add(w)
    return out


def _near_dup(headline: str, others: List[str], company: str = "", thresh: float = 0.5) -> bool:
    """True when the headline retells one of `others`. Ignores the company name, which every
    headline for that ticker repeats, so only the words describing the event are compared."""
    drop = _words(company) | {"group", "holding", "technologies", "energie", "platform"}
    a = _words(headline, drop)
    if len(a) < 3:
        return False
    for h in others:
        b = _words(h, drop)
        if len(b) < 3:
            continue
        if len(a & b) / min(len(a), len(b)) >= thresh:
            return True
    return False


SAME_STORY = 0.8  # this much overlap is the same story; between 0.5 and this the AI decides
# a word that can turn the outcome of a story around: when only the newer headline has it, it is never dropped unread
OUTCOME = {"approve", "approved", "approval", "reject", "rejected", "block", "blocked", "cancel", "cancelled", "canceled",
           "delay", "delayed", "halt", "halted", "withdraw", "withdrawn", "drop", "dropped", "win", "won", "lose", "lost",
           "raise", "raised", "cut", "lower", "lowered", "resign", "resigned", "settle", "settled", "complete", "completed",
           "close", "closed", "terminate", "terminated", "suspend", "suspended", "ban", "banned", "beat", "missed"}


def _same_story(headline: str, others: List[str], company: str = "") -> bool:
    """A plain retelling, safe to drop without asking the AI."""
    new = _words(headline)
    return any(_near_dup(headline, [h], company, SAME_STORY) and not ((new - _words(h)) & OUTCOME) for h in others)


def _is_junk(it: dict) -> bool:
    low = f"{it['headline']} {it['source']}".lower()
    return any(re.search(p, low) for p in JUNK_PATTERNS) or _junk_source(it)


def _junk_source(it: dict) -> bool:
    """Publisher check on the publisher only (the source field and the " - Publisher" ending of the headline),
    never on the headline text: a publisher can share its name with a company that is being followed."""
    m = re.search(r"\s-\s([^-]{2,60})$", it.get("headline") or "")
    pub = f"{it.get('source') or ''} {m.group(1) if m else ''}".lower()
    return any(s in pub for s in JUNK_SOURCES)


def _parse_json(text: str) -> Optional[dict]:
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except ValueError:
        return None


def _ai_models() -> List[str]:
    models = [m for m in (AI_MODEL, AI_FALLBACK_MODEL) if m]
    return [m for i, m in enumerate(models) if m not in models[:i] and m not in AI_STATE["exhausted"]]


def _note(err: str) -> None:
    print(f"AI: {err}")
    AI_STATE["errors"].append(err)


def ai_call(user_msg: str, system: str = "") -> Optional[dict]:
    """One request, tried on the main model and then on the fallback model.
    Temporary faults (network, 5xx, per-minute limit) are retried with a pause; a model whose daily quota
    is used up is skipped until the quota resets. Returns None only when every model failed."""
    if AI_STATE["daily_quota"] or AI_STATE["rate_limited"]:
        return None  # brake: do not keep knocking once every provider said no
    per_minute_hit = False
    for model in _ai_models():
        body = {"model": model, "temperature": 0, "response_format": {"type": "json_object"},
                "messages": [{"role": "system", "content": system or SYSTEM_PROMPT}, {"role": "user", "content": user_msg}]}
        waits = [5, 15]
        attempt = 0
        while attempt < 4:
            attempt += 1
            AI_STATE["calls"] += 1
            try:
                r = requests.post(f"{AI_BASE_URL}/chat/completions", timeout=90,
                                  headers={"Authorization": f"Bearer {AI_API_KEY}"}, json=body)
            except requests.RequestException as exc:
                _note(f"{model}: network error ({type(exc).__name__})")
                if waits:
                    time.sleep(waits.pop(0))
                    continue
                break
            if r.status_code == 429:
                text = r.text.lower()
                if "perday" in text or "per day" in text or "daily" in text or "requests_per_day" in text:
                    _note(f"{model}: daily quota used up")
                    AI_STATE["exhausted"].add(model)
                    break
                if not per_minute_hit:
                    per_minute_hit = True
                    _note(f"{model}: per-minute limit, waiting once")
                    time.sleep(40)
                    continue
                _note(f"{model}: still limited")
                break
            if r.status_code == 400 and "response_format" in body:
                body.pop("response_format")  # some providers do not support JSON mode
                continue
            if r.status_code >= 500:
                _note(f"{model}: HTTP {r.status_code} (provider busy)")
                if waits:
                    time.sleep(waits.pop(0))
                    continue
                break
            if r.status_code != 200:
                _note(f"{model}: HTTP {r.status_code}")
                break  # e.g. unknown model name: try the next model
            try:
                out = _parse_json(r.json()["choices"][0]["message"]["content"])
            except (KeyError, IndexError, ValueError):
                out = None
            if out is None:
                _note(f"{model}: unreadable response")
                if waits:
                    waits.pop(0)
                    continue
                break
            AI_STATE["used"].add(model)
            return out
    if not _ai_models():
        AI_STATE["daily_quota"] = True  # every model is out of quota: pause until the reset
    elif per_minute_hit:
        AI_STATE["rate_limited"] = True  # stop for this scan, try again next scan
    return None


# ---------------------------------------------------------------- learning from the investor's votes
FEEDBACK_TOKEN = env("FEEDBACK_TOKEN", "")
MAIL_REPO = env("MAIL_REPO")              # private repository that רלוונטי-לי sends the mails to
MAIL_READ_TOKEN = env("MAIL_READ_TOKEN")  # may only read that repository; reaches the app encrypted
LEARN_EVERY_HOURS = 20
LEARN_MIN_VOTES = 5
FEEDBACK_BLOCK = ""  # rules and examples learned from the votes, added to every rating request

REASONS = {
    "small": "too small or not material for this company",
    "dup": "a repeat of news he had already been told",
    "old": "old news",
    "notabout": "not really about this company",
    "noise": "commentary, opinion or market noise rather than news",
    "topic": "this kind of topic does not interest him",
}

LEARN_PROMPT = """You tune the news filter of a professional equity investor. Below are news items he and his
colleague voted on in the app: WANTED (thumbs up) or NOT WANTED (thumbs down), sometimes with a reason they picked
and sometimes with a note in their own words. "shown" tells whether the filter had let the item through: a NOT WANTED
item that was shown is a mistake to stop repeating; a WANTED item that was hidden is a mistake in the other direction.

Write the rules the filter should follow from now on to match his taste:
- at most 10 rules, each short and concrete;
- a rule must name the DISTINGUISHING feature (size relative to the company, source, kind of information, stage of a
  process), never just a topic: one unwanted contract does not mean contracts are unwanted;
- look for contrasts: when similar items got opposite votes, the rule is whatever separates them;
- write a general rule only when at least two votes support it, or one vote carries a reason or a note; a single
  unexplained vote is not enough for a rule;
- his notes are his own words and weigh the most; follow them closely and keep their numbers and names;
- when votes contradict each other, follow the more recent ones; do not repeat obvious general rules.
Return JSON only: {"rules_en": ["rule", ...], "rules_he": ["the same rule in clear, natural Hebrew", ...]}"""


def _parse_votes(raw: str) -> Dict[str, list]:
    try:
        data = json.loads(raw or "{}")
        votes = data.get("v", {}) if isinstance(data, dict) else {}
        return {str(k): v for k, v in votes.items() if isinstance(v, list) and v and v[0] in (1, -1)}
    except (ValueError, AttributeError):
        return {}


def apply_votes(alerts: List[dict], votes: Dict[str, list], learned: dict) -> dict:
    """Marks each item with its vote and keeps a lasting record of the voted items (alerts are pruned after
    14 days; what was learned from them must not be)."""
    examples = {e["h"]: e for e in learned.get("examples", [])}
    up = down = 0
    for a in alerts:
        v = votes.get(str(a.get("id")))
        if not v:
            a.pop("vote", None)
            continue
        a["vote"] = v[0]
        up, down = up + (v[0] == 1), down + (v[0] == -1)
        reason = v[2] if len(v) > 2 and v[2] in REASONS else ""
        note = " ".join(str(v[3]).split())[:200] if len(v) > 3 and v[3] else ""
        examples[a.get("headline", "")] = {"t": a.get("ticker", ""), "h": a.get("headline", ""), "v": v[0],
                                          "shown": a.get("ai_keep") != 0, "c": a.get("ai_category", ""),
                                          "s": a.get("ai_score"), "at": v[1] if len(v) > 1 else 0,
                                          "r": reason, "n": note}
    learned["examples"] = sorted(examples.values(), key=lambda e: e.get("at", 0))[-120:]
    return {"up": up, "down": down}


def learn(learned: dict, now_dt: datetime) -> bool:
    """Once a day, when there are new votes, distils them into rules (one AI request)."""
    ex = [e for e in learned.get("examples", []) if not topics.is_topic(e.get("t"))]
    fingerprint = hashlib.sha256(json.dumps([(e["h"], e["v"], e.get("r"), e.get("n")) for e in ex]).encode()).hexdigest()[:16]
    last = learned.get("at") or ""
    due = not last or now_dt - datetime.fromisoformat(last) >= timedelta(hours=LEARN_EVERY_HOURS)
    if len(ex) < LEARN_MIN_VOTES or fingerprint == learned.get("fingerprint") or not due or not AI_API_KEY:
        return False
    lines = [f"{'WANTED' if e.get('v') == 1 else 'NOT WANTED'} | shown: {'yes' if e.get('shown') else 'no'} | "
             f"{e.get('t', '')} | category: {e.get('c') or '-'} | {e.get('h', '')}" + _why(e) for e in ex[-80:]]
    out = ai_call("VOTES:\n" + "\n".join(lines), system=LEARN_PROMPT)
    if not out or not isinstance(out.get("rules_en"), list):
        return False
    learned.update(rules_en=[str(r) for r in out["rules_en"][:10]],
                   rules_he=[str(r) for r in (out.get("rules_he") or [])[:10]],
                   at=now_dt.isoformat(), fingerprint=fingerprint, votes_used=len(ex))
    return True


def _why(e: dict) -> str:
    parts = []
    if e.get("r"):
        parts.append(f"reason: {REASONS[e['r']]}")
    if e.get("n"):
        parts.append(f'his note: "{e["n"]}"')
    return (" | " + " | ".join(parts)) if parts else ""


def feedback_block(learned: dict) -> str:
    rules = learned.get("rules_en") or []
    ex = [e for e in learned.get("examples", []) if not topics.is_topic(e.get("t"))]  # topics.py reads its own votes
    no = [e for e in ex if e["v"] == -1][-12:]
    yes = [e for e in ex if e["v"] == 1][-8:]
    if not rules and not no and not yes:
        return ""
    parts = ["\n\nTHE INVESTOR'S OWN FEEDBACK - learned from his votes. Where it conflicts with the general rules above, follow it."]
    if rules:
        parts.append("Rules:\n" + "\n".join(f"- {r}" for r in rules))
    if no or yes:
        parts.append("How to use the examples below: an item resembles an example only if the SAME REASON applies to it "
                     "(size, source, kind of information, stage of a process) - never because it shares a topic. A $20 million "
                     "contract he did not want says nothing against a $2 billion contract. An example with no reason and no note "
                     "counts only for items that are nearly identical to it.")
    if no:
        parts.append("Items he did NOT want:\n" + "\n".join(f"- {e['t']}: {e['h']}" + _why(e) for e in no))
    if yes:
        parts.append("Items he DID want:\n" + "\n".join(f"- {e['t']}: {e['h']}" + _why(e) for e in yes))
    return "\n\n".join(parts)


def _sec_fallback(it: dict) -> None:
    score = it.get("sec_score", 5)
    it.update(ai_score=score, ai_category="filing", ai_keep=1 if score >= min(AI_MIN_SCORE, 4) else 0)


def classify(items: List[dict], recent: Dict[str, List[str]], paused: bool = False) -> tuple:
    """Rates every item. Returns (stats, unrated) - unrated news waits for the next scan."""
    pending, unrated = [], []
    for it in items:
        if it["kind"] == "sec":
            if it.get("excerpt") and AI_API_KEY and not paused:
                pending.append(it)
            else:
                _sec_fallback(it)
            continue
        if _is_junk(it):
            it.update(ai_score=1, ai_category="market_chatter", ai_keep=0)
            continue
        seen_for_ticker = recent.get(it["ticker"], [])
        if _norm(it["headline"]) in {_norm(h) for h in seen_for_ticker} or \
                _same_story(it["headline"], seen_for_ticker, WATCHLIST[it["ticker"]]["name"]):
            it.update(ai_score=1, ai_category="duplicate", ai_keep=0)
            continue
        pending.append(it)

    if not AI_API_KEY:
        return {"ai_ok": False, "ai_label": "ללא מפתח AI"}, pending
    if paused:
        return {"ai_ok": False, "ai_label": "מכסת AI נוצלה"}, pending

    ok_any, failed, size = False, 0, 10
    for start in range(0, len(pending), size):
        chunk = pending[start:start + size]
        if AI_STATE["daily_quota"] or AI_STATE["rate_limited"] or start // size >= MAX_AI_CALLS_PER_RUN:
            unrated.extend(chunk)  # brake / per-scan cap: the rest waits for the next scan
            continue
        tickers = sorted({it["ticker"] for it in chunk})
        lines = [f"[{n}] Company: {WATCHLIST[it['ticker']]['name']} ({it['ticker']}) | Published: {(it.get('published') or 'unknown')[:16]}"
                 + (f" | Headline: {it['he']} | Source: SEC filing | Excerpt: {it['excerpt']}" if it["kind"] == "sec" else
                    f" | Headline: {it['headline']} | Source: {it['source']}"
                    + ("" if it.get("official") or it.get("yt") or _named(it) else " | Named in headline: NO")
                    + (f" | Excerpt: {(it.get('fh_summary') or '')[:400]}" if it.get("yt") else "")) for n, it in enumerate(chunk)]
        rec = []
        for t in tickers:  # the ten latest, plus any older one that a new item resembles, so the AI can compare them
            had = recent.get(t, [])
            like = [h for h in had[10:] if any(it["ticker"] == t and _near_dup(it["headline"], [h], WATCHLIST[t]["name"]) for it in chunk)]
            if had:
                rec.append(f"{t}: " + " || ".join(had[:10] + like[:5]))
        user = f"TODAY (UTC): {datetime.now(timezone.utc):%Y-%m-%d %H:%M}\n\nITEMS:\n" + "\n".join(lines) + "\n\nRECENT headlines already delivered:\n" + ("\n".join(rec) or "(none)")
        out = ai_call(user, system=SYSTEM_PROMPT + FEEDBACK_BLOCK)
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
                unrated.append(it)
                continue
            try:
                score = max(1, min(5, int(r.get("score", 2))))
            except (TypeError, ValueError):
                score = 2
            cat = str(r.get("category", "other")).lower().strip()
            cat = cat if cat in CATEGORY_HE else "other"
            about = r.get("about_company", True) not in (False, "false", 0)
            dup = r.get("duplicate", False) in (True, "true", 1)
            if not about:
                score, cat = 1, "off_topic"
            keep = about and score >= AI_MIN_SCORE and not dup
            if dup and about:
                cat = "duplicate"
            it.update(ai_score=score, ai_category=cat, ai_keep=1 if keep else 0)
            if not keep:
                it.pop("excerpt", None)  # a kept filing keeps its text for the brief
            he = str(r.get("he") or "").strip()
            if keep and he:
                it["he"] = he[:200]
            if keep:  # new kept headlines count as "recent" for duplicates later in this scan
                recent.setdefault(it["ticker"], []).insert(0, it["headline"])
        if start + size < len(pending) and not (AI_STATE["daily_quota"] or AI_STATE["rate_limited"]):
            time.sleep(15)  # free tiers allow only a few requests per minute
    for it in [u for u in unrated if u["kind"] == "sec"]:  # a filing never waits: without the AI it keeps the rule-based title
        unrated.remove(it)
        _sec_fallback(it)
    label = AI_MODEL if (ok_any or not pending) else f"{AI_MODEL} · לא הגיב"
    if AI_STATE["daily_quota"]:
        label = "מכסת AI נוצלה"
    return {"ai_ok": ok_any or not pending, "ai_label": label, "ai_failed_chunks": failed}, unrated


TRANSLATE_PROMPT = """Translate financial news headlines for an Israeli institutional investor.
For each numbered item return {"results":[{"i":<n>,"he":"<short natural Hebrew headline, up to ~14 words, company names and tickers stay in English, numbers as digits>"}]}.
Return JSON only."""


def _about(a: dict) -> str:
    """Who an item is about, as the AI is told: a company with its ticker, or a topic."""
    t = a["ticker"]
    return topics.label(t) if topics.is_topic(t) else f"{WATCHLIST.get(t, {}).get('name', t)} ({t})"


def translate_missing(alerts: List[dict], limit: int = 40) -> int:
    """Adds Hebrew to already-delivered news that predates the Hebrew feature (a few per scan)."""
    todo = [a for a in alerts if a.get("kind") == "news" and a.get("ai_keep", 1) and not a.get("he")][-limit:]
    if not todo or not AI_API_KEY:
        return 0
    lines = [f"[{n}] {_about(a)}: {a['headline']}" for n, a in enumerate(todo)]
    out = ai_call("\n".join(lines), system=TRANSLATE_PROMPT)
    done = 0
    for r in (out or {}).get("results", []) if isinstance((out or {}).get("results"), list) else []:
        try:
            a = todo[int(r.get("i"))]
        except (TypeError, ValueError, IndexError):
            continue
        if r.get("he"):
            a["he"] = str(r["he"]).strip()[:200]
            done += 1
    return done

# ---------------------------------------------------------------------------
# Brief: a factual paragraph from the article itself (no analysis), in English and Hebrew, with the event's date
# ---------------------------------------------------------------------------
BRIEF_BATCH = 5
BRIEF_MAX_CALLS = 3        # per scan, on top of the filter's calls
BRIEF_TRIES = 3            # scans in which a delivered item may still get its brief
BRIEF_MAX_AGE_H = 12
ARTICLE_CHARS = 1500
PAGE_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                              "Chrome/124.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml", "Accept-Language": "en-US,en;q=0.8"}
BOILER = re.compile(r"(cookie|subscribe|sign up|sign in|newsletter|all rights reserved|copyright|©|advertis|"
                    r"privacy policy|terms of (use|service)|javascript|your browser|click here|read more|follow us|"
                    r"get the app|download the app|this article was|reporting by|editing by)", re.I)
BRIEF_PROMPT = """You write the short factual brief shown under a news headline to a professional equity analyst.
For each numbered item you get the headline, the date it was published and text taken from the article itself (or from the company's filing or press release).
Write ONLY facts that appear in that text: what happened, amounts, volumes, products, places, parties and timing. No opinion, no analysis, no "this matters because", no reaction of the market, no predictions, nothing from your own knowledge. Never invent a number.
If the text says nothing beyond the headline, return "" for en and he.
Text that comes from a video description: use only its statements about the content; ignore links, hashtags, timestamps, channel promotion and calls to subscribe. When an executive is interviewed, say who and the main point he or she made.
Hebrew text uses Hebrew letters only (never Arabic letters); company names and tickers stay in English.
event_date: the day on which the reported event itself happened or was announced, as YYYY-MM-DD, when the text states it or clearly implies it (for example "on Monday" relative to the publication date); otherwise "".
If that day differs from the publication date, the brief must say when it happened (for example "The deal was announced on 12 December.").
Return JSON only:
{"results":[{"i":<n>,"en":"<2-3 sentences in English, at most ~70 words>","he":"<the same paragraph in natural Hebrew; company names and tickers stay in English; numbers as digits>","title_en":"<only for an SEC filing: a short English headline stating its subject; otherwise empty>","event_date":"<YYYY-MM-DD or empty>"}]}"""


def gnews_resolve(url: str) -> str:
    """The publisher's own address behind a news.google.com link (the same steps a browser takes); "" if unknown."""
    m = re.search(r"news\.google\.com/(?:rss/)?articles/([A-Za-z0-9_\-]+)", url or "")
    if not m:
        return url
    aid = m.group(1)
    try:  # older links carry the address inside them
        raw = base64.urlsafe_b64decode(aid + "=" * (-len(aid) % 4))
        if b"AU_yqL" not in raw:
            hit = re.search(rb"https?://[\x21-\x7e]+", raw)
            if hit:
                return hit.group(0).decode("ascii", "ignore")
    except (ValueError, TypeError):
        pass
    try:
        page = requests.get(f"https://news.google.com/rss/articles/{aid}", headers=PAGE_HEADERS, timeout=12)
        sg = re.search(r'data-n-a-sg="([^"]+)"', page.text)
        ts = re.search(r'data-n-a-ts="([^"]+)"', page.text)
        if page.status_code != 200 or not sg or not ts:
            return ""
        req = ["Fbv4je", '["garturlreq",[["X","X",["X","X"],null,null,1,1,"US:en",null,1,null,null,null,null,null,0,1],'
                         '"X","X",1,[1,1,1],1,1,null,0,0,null,0],"' + aid + '",' + ts.group(1) + ',"' + sg.group(1) + '"]']
        r = requests.post("https://news.google.com/_/DotsSplashUi/data/batchexecute", timeout=12,
                          headers={**PAGE_HEADERS, "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"},
                          data="f.req=" + urllib.parse.quote(json.dumps([[req]])))
        body = json.loads(r.text.split("\n\n", 1)[1])[:-2]
        out = json.loads(body[0][2])[1]
        return out if isinstance(out, str) and out.startswith("http") else ""
    except (requests.RequestException, ValueError, IndexError, KeyError, TypeError):
        return ""


def _meta(html_text: str, *names: str) -> str:
    for n in names:
        for tag in re.findall(r"<meta\b[^>]*>", html_text, re.I):
            if not re.search(r'(?:property|name)\s*=\s*["\']' + re.escape(n) + r'["\']', tag, re.I):
                continue
            m = re.search(r'content\s*=\s*(["\'])(.*?)\1', tag, re.I | re.S)
            if m and len(m.group(2).strip()) >= 20:
                return " ".join(htmllib.unescape(m.group(2)).split())
    return ""


def page_text(html_text: str) -> str:
    """The lead of an article page: its own summary line and first real paragraphs."""
    html_text = html_text[:800000]
    desc = _meta(html_text, "og:description", "description", "twitter:description")
    body = re.sub(r"(?is)<(script|style|noscript|nav|header|footer|aside|form)[^>]*>.*?</\1>", " ", html_text)
    art = re.search(r"(?is)<article[^>]*>(.*?)</article>", body)
    paras = []
    for p in re.findall(r"(?is)<p[^>]*>(.*?)</p>", art.group(1) if art else body):
        t = " ".join(htmllib.unescape(re.sub(r"<[^>]+>", " ", p)).split())
        if len(t) >= 60 and not BOILER.search(t) and t not in paras and t != desc:
            paras.append(t)
        if sum(len(x) for x in paras) > ARTICLE_CHARS:
            break
    text = " ".join(([desc] if desc else []) + paras)
    return text[:ARTICLE_CHARS] if len(text) >= 50 else ""


def article_text(it: dict) -> str:
    """Text to build the brief from; "" when the page cannot be read. A Google News item gets its real address."""
    try:
        return _article_text(it)
    except Exception:  # noqa: BLE001 - one broken page must not cost the other items their brief
        return ""


def _article_text(it: dict) -> str:
    if it.get("kind") == "sec":
        return it.get("excerpt") or ""
    if it.get("yt") or (it.get("fed") and it.get("fh_summary")):  # a video's description, or the text fed.py read
        return it.get("fh_summary") or ""
    url = it.get("url") or ""
    if "news.google.com" in url:
        real = gnews_resolve(url)
        if not real:
            return ""
        it["url"], it["gurl"] = real, url
        url = real
    try:
        r = requests.get(url, headers=PAGE_HEADERS, timeout=15)
        text = page_text(r.text) if r.status_code == 200 and "html" in r.headers.get("Content-Type", "html") else ""
    except requests.RequestException:
        text = ""
    if len(text) < 200 and it.get("fh_summary"):
        text = (it["fh_summary"] + " " + text).strip()[:ARTICLE_CHARS]
    return text


def add_briefs(alerts: List[dict]) -> dict:
    """Gives recently delivered items their factual paragraph. A few AI calls per scan at most."""
    now = datetime.now(timezone.utc)
    cut = (now - timedelta(hours=BRIEF_MAX_AGE_H)).isoformat()
    todo = [a for a in alerts if a.get("ai_keep", 1) and a.get("kind") in ("news", "sec") and "brief_en" not in a
            and not a.get("no_text") and int(a.get("brief_tries", 0)) < BRIEF_TRIES
            and (a.get("created_at") or "") >= cut][-BRIEF_BATCH * BRIEF_MAX_CALLS:]
    if not todo or not AI_API_KEY:
        return {"todo": len(todo), "done": 0}
    with ThreadPoolExecutor(max_workers=6) as pool:
        texts = list(pool.map(article_text, todo))
    ready = []
    for a, t in zip(todo, texts):
        if t:
            ready.append((a, t))
        else:
            a["brief_tries"] = int(a.get("brief_tries", 0)) + 1
            if a["brief_tries"] >= 2 or a.get("kind") == "sec":
                a["no_text"] = True  # the page cannot be read: the item stays a headline with a link
    done = 0
    for n in range(0, len(ready), BRIEF_BATCH):
        if AI_STATE["daily_quota"] or AI_STATE["rate_limited"]:
            break
        chunk = ready[n:n + BRIEF_BATCH]
        lines = []
        for i, (a, t) in enumerate(chunk):
            head = a.get("he") if a.get("kind") == "sec" else a.get("headline")
            lines.append(f"[{i}] {'Topic' if topics.is_topic(a['ticker']) else 'Company'}: {_about(a)}"
                         f" | Published: {(a.get('published') or a.get('created_at') or '')[:16]}"
                         f" | {'SEC filing' if a.get('kind') == 'sec' else 'Headline'}: {head}\nText: {t}")
        out = ai_call("\n\n".join(lines), system=BRIEF_PROMPT)
        results = (out or {}).get("results") if isinstance(out, dict) else None
        got = set()
        for r in results if isinstance(results, list) else []:
            try:
                a = chunk[int(r.get("i"))][0]
            except (TypeError, ValueError, IndexError):
                continue
            got.add(id(a))
            a["brief_en"] = str(r.get("en") or "").strip()[:700]
            a["brief_he"] = str(r.get("he") or "").strip()[:700]
            ed = str(r.get("event_date") or "").strip()
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", ed):
                a["event_date"] = ed
            if a.get("kind") == "sec" and r.get("title_en"):
                a["title_en"] = str(r["title_en"]).strip()[:200]
            a.pop("excerpt", None)
            a.pop("fh_summary", None)
            done += 1
        for a, _ in chunk:
            if id(a) not in got:
                a["brief_tries"] = int(a.get("brief_tries", 0)) + 1
        if n + BRIEF_BATCH < len(ready):
            time.sleep(15)
    for a in todo:
        if a.get("no_text") or int(a.get("brief_tries", 0)) >= BRIEF_TRIES:
            a.pop("excerpt", None)
    return {"todo": len(todo), "texts": len(ready), "done": done}


# ---------------------------------------------------------------- the last check before something is shown
TOLD_HOURS = 72           # how far back a story counts as already told
FINAL_BATCH = 20          # items in one request
FINAL_MAX_CALLS = 2       # per scan; what is left over is checked in the next one
FINAL_HOURS = 48          # items on the board that were never checked (older, or the AI did not answer) are checked up to this age
FINAL_DROP = {"repeat": "duplicate", "passing": "off_topic", "wrong_chat": "off_topic", "minor": "minor", "talk": "market_chatter"}

FINAL_PROMPT = """You are the last editor before news reaches a professional investor in large US-listed stocks. A first filter already let these items through, and it lets too much through. He complains about three things: the same story again from another outlet, items that only mention the company, and items in a macro or region chat that have nothing to do with it.
Each item names its chat: a stock, or one of the topic chats US macro, Developed Asia, China, Europe.
ALREADY TOLD lists what he has seen, oldest first, each with an id. The items to check have ids too. An item can repeat an ALREADY TOLD line or an item above it.

For every item give one verdict:
 keep = the item brings a new, concrete fact that belongs in its chat.
 repeat = the same event was already told: another outlet, angle, detail, reaction, analysis, market move because of it, or a fuller account of it. Not a repeat when the event moved on (decided, signed, blocked, reversed, completed, a new figure, a new date). Give in "of" the id of the line that told it. Without such an id it is not a repeat.
 passing = stock chat: the fact is about someone or something else and the company is only named.
 wrong_chat = topic chat: the story is about one company (its products, deals, results, staff, shares or lawsuits) and not about a government, a central bank, an economy or a whole market; or it does not concern that region. A company as the TARGET of an official act (export ban, sanctions, tariff, antitrust ruling) does belong.
 minor = true and new, but too small to change how anyone values the company or the market.
 talk = opinion, forecast, preview, explainer, recap, a commentator's or fund's view, or a price move without a new cause.
Results, guidance, acquisitions, a new rating or target by a known bank, a regulator's decision, a change of CEO or CFO, a rate decision, an official figure or a new tariff are never "minor" or "talk".
If you are not sure, keep. Your training data is older than these headlines: never drop one because a name, level or event differs from what you remember.
Return JSON only: {"results":[{"id":<id>,"verdict":"keep|repeat|passing|wrong_chat|minor|talk","of":<id or null>}]}"""


def final_check(alerts: List[dict], learned: dict) -> dict:
    """A second look at everything about to be shown, next to what was already told. What it turns down moves to the
    filtered panel, it is never deleted. Without an answer from the AI the items stay as they are and are asked about
    again in the next scan, so a fault here can never hide news."""
    now = datetime.now(timezone.utc)
    shown = [a for a in alerts if a.get("ai_keep", 1) and (a.get("created_at") or "") >= (now - timedelta(hours=TOLD_HOURS)).isoformat()]
    fresh = (now - timedelta(hours=FINAL_HOURS)).isoformat()
    todo = [a for a in shown if a.get("kind") == "news" and not a.get("checked") and not a.get("fed") and a.get("vote") != 1
            and a["created_at"] >= fresh]
    stats = {"todo": len(todo), "checked": 0, "dropped": 0}
    if not AI_API_KEY:
        return stats
    # the newest first; inside a request the oldest leads, so that the first account of a story is the one that stays
    batches = [sorted(todo[max(0, end - FINAL_BATCH):end], key=lambda a: a["id"]) for end in range(len(todo), 0, -FINAL_BATCH)]
    for n, batch in enumerate(batches[:FINAL_MAX_CALLS]):
        if AI_STATE["daily_quota"] or AI_STATE["rate_limited"]:
            break
        if n or AI_STATE["calls"]:
            time.sleep(10)  # free tiers allow only a few requests per minute
        chats, ids, by_id = {a["ticker"] for a in batch}, {a["id"] for a in batch}, {a["id"]: a for a in shown}
        any_topic = any(topics.is_topic(t) for t in chats)
        told = [a for a in shown if a.get("ai_keep", 1) and a["id"] not in ids
                and (a["ticker"] in chats or (any_topic and topics.is_topic(a["ticker"])))][-150:]
        line = lambda a: f"[{a['id']}] {_about(a)}: " + ((a.get("he") or a["headline"]) if a.get("kind") == "sec" else a["headline"])
        user = (f"TODAY (UTC): {now:%Y-%m-%d %H:%M}\n\nALREADY TOLD:\n" + ("\n".join(map(line, told)) or "(none)")
                + "\n\nITEMS TO CHECK:\n" + "\n".join(line(a) + f" | Published: {(a.get('published') or '')[:16]}" for a in batch))
        votes = FEEDBACK_BLOCK + (topics._feedback(sys.modules[__name__], learned) if any_topic else "")
        out = ai_call(user, system=FINAL_PROMPT + votes)
        for r in (out or {}).get("results") or [] if isinstance((out or {}).get("results"), list) else []:
            try:
                a, verdict = by_id[int(r["id"])], str(r.get("verdict") or "").lower().strip()
            except (TypeError, ValueError, KeyError, AttributeError):
                continue
            if a["id"] not in ids or a.get("checked"):
                continue
            a["checked"] = 1
            stats["checked"] += 1
            if verdict not in FINAL_DROP or (a.get("ai_score") == 5 and verdict in ("minor", "talk")):
                continue
            topic = topics.is_topic(a["ticker"])
            if verdict == "repeat":  # believed only when it points at an earlier line of the same chat that is still shown
                try:
                    old = by_id[int(r.get("of"))]
                except (TypeError, ValueError, KeyError):
                    continue
                if old["id"] >= a["id"] or not old.get("ai_keep", 1) or \
                        not (old["ticker"] == a["ticker"] or (topic and topics.is_topic(old["ticker"]))):
                    continue
            if (verdict == "wrong_chat") != topic and verdict in ("wrong_chat", "passing"):
                continue
            cat = FINAL_DROP[verdict]
            a.update(ai_keep=0, ai_category=cat, category_he=CATEGORY_HE[cat])
            stats["dropped"] += 1
    return stats


def trim(alerts: List[dict], cutoff: str) -> List[dict]:
    """Everything shown stays for KEEP_DAYS; filtered items get the room that is left, newest first. Order is kept."""
    fresh = [a for a in alerts if a["created_at"] >= cutoff]
    shown = [n for n, a in enumerate(fresh) if a.get("ai_keep", 1)][-MAX_ALERTS:]
    room = MAX_ALERTS - len(shown)
    hidden = [n for n, a in enumerate(fresh) if not a.get("ai_keep", 1)]
    keep = set(shown) | set(hidden[-room:] if room else [])
    return [a for n, a in enumerate(fresh) if n in keep]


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
    if len(WATCHLIST) < 5:
        sys.exit(f"WATCHLIST secret is missing or unreadable ({len(WATCHLIST)} companies found). "
                 "Add it under Settings > Secrets and variables > Actions; nothing was published.")

    crypto = json.loads((args.site / "crypto.json").read_text())
    key = derive_key(PASSWORD, crypto["salt"], crypto["iter"])

    # previous state
    alerts: List[dict] = []
    prev_meta: dict = {}
    prev_pending: List[dict] = []
    sources_state: Dict[str, dict] = {}
    learned: dict = {}
    cik_cache: Dict[str, str] = {}
    yt_state: dict = {}
    topic_state: dict = {}
    prev_alerts = args.prev / "alerts.enc"
    if prev_alerts.exists():
        try:
            payload = json.loads(decrypt(key, json.loads(prev_alerts.read_text())))
            alerts, prev_meta = payload.get("alerts", []), payload.get("meta", {})
            prev_pending = payload.get("pending", [])
            sources_state = payload.get("sources", {})
            learned = payload.get("learned", {})
            cik_cache = payload.get("cik_cache", {})
            yt_state = payload.get("youtube", {})
            topic_state = payload.get("topics", {})
        except (InvalidTag, ValueError, KeyError):
            print("Previous alerts could not be decrypted (password or salt changed) - starting fresh.")
    seen: Dict[str, str] = {}
    if (args.prev / "state.json").exists():
        try:
            state = json.loads((args.prev / "state.json").read_text())
            if "ct" in state:  # encrypted like the alerts: the hashes alone would let anyone test which stocks are followed
                state = json.loads(decrypt(key, state))
            seen = state.get("seen", {})  # an older, unencrypted file is still read once, then replaced
        except (InvalidTag, ValueError, KeyError):
            print("Previous state could not be read (password or salt changed) - starting fresh.")
    first_run = not seen
    edit_stats = apply_watchlist_edits(os.environ.get("WATCHLIST_EDITS", ""), cik_cache)
    if edit_stats.get("added") or edit_stats.get("removed"):
        print(f"watchlist edits: {len(edit_stats['added'])} added, {len(edit_stats['removed'])} removed")

    for m in WATCHLIST.values():
        for full, press in PRESS_NAMES.items():
            if m["name"].lower().startswith(full) and f"aka:{press}" not in m["sources"]:
                m["sources"] = m["sources"] + [f"aka:{press}"]

    # scan
    scan = Scan(seen)
    scan.round = int(prev_meta.get("runs", 0))
    try:
        scan.last_run = datetime.fromisoformat(prev_meta["last_run"])
    except (KeyError, ValueError, TypeError):
        pass
    t0 = time.time()
    for ticker, meta in WATCHLIST.items():
        try:
            scan.sec(ticker, meta.get("cik", ""))
            scan.rss(ticker, meta["name"])
            if FINNHUB_API_KEY:  # a second, independent source next to Google News
                scan.finnhub(ticker)
        except Exception as exc:  # noqa: BLE001
            scan.errors += 1
            print(f"collector error: {type(exc).__name__}")
        time.sleep(args.delay)
    try:
        official_stats = scan.official(sources_state)
    except Exception as exc:  # noqa: BLE001 - official sources must never stop the scan
        official_stats = {"error": type(exc).__name__}
        print(f"official sources error: {type(exc).__name__}")
    try:  # YouTube: news channels, the companies' own channels, executive interviews
        import youtube
        yt_stats = youtube.run(YOUTUBE_API_KEY, yt_state, scan, WATCHLIST, _date_problem)
    except Exception as exc:  # noqa: BLE001 - YouTube must never stop the scan
        yt_stats = {"error": type(exc).__name__}
    if yt_stats.get("added"):
        yt_state["last_added"] = datetime.now(timezone.utc).isoformat()
    yt_stats["last_added"] = yt_state.get("last_added")  # shown in the app's status line
    print(f"youtube: {yt_stats.get('added', 0)} new, {yt_stats.get('units_today', 0)} units today, "
          f"{yt_stats.get('errors', 0)} errors")
    live = {spec for m in WATCHLIST.values() for spec in m.get("sources", [])}
    sources_state = {k: v for k, v in sources_state.items() if k in live}

    # scans in a row in which each stock's Google News search was refused; shown in the app from the fourth on
    fails_before = prev_meta.get("news_failed") or {}
    news_failed = {t: int(fails_before.get(t, 0)) + 1 for t in scan.news_failed}

    # classify
    since = (datetime.now(timezone.utc) - timedelta(hours=TOLD_HOURS)).isoformat()

    # clean the board: where a story already shown was retold later, hide the retelling
    shown_titles: Dict[str, List[str]] = {}
    for a in sorted(alerts, key=lambda x: x.get("created_at") or ""):
        if a.get("kind") != "news" or a.get("ai_keep", 1) == 0 or (a.get("created_at") or "") < since:
            continue
        t = a.get("ticker", "")
        if topics.is_topic(t):  # a decision often repeats the words of its own preview; topics.py compares them itself
            continue
        earlier = shown_titles.setdefault(t, [])
        if _same_story(a.get("headline", ""), earlier, WATCHLIST.get(t, {}).get("name", "")):
            a.update(ai_keep=0, ai_category="duplicate", category_he=CATEGORY_HE["duplicate"])
        else:
            earlier.insert(0, a.get("headline", ""))

    recent: Dict[str, List[str]] = {}
    for a in reversed(alerts):
        if a.get("kind") == "news" and a.get("ai_keep", 1) != 0 and a["created_at"] >= since:
            recent.setdefault(a["ticker"], []).append(a["headline"])
    # migration: old news rated under a looser rule (or never rated) is re-judged by today's threshold
    for a in alerts:
        if a.get("kind") == "news" and a.get("ai_keep", 1):
            if a.get("ai_score") is None:
                a.update(ai_keep=0, ai_category="unscored", category_he=CATEGORY_HE["unscored"])
            elif a["ai_score"] < AI_MIN_SCORE:
                a["ai_keep"] = 0
        if a.get("kind") == "sec" and not a.get("he"):
            m = re.match(r"SEC Filing (\S+(?: \S+)?) \(", a.get("headline", ""))
            items = (a.get("summary") or "").replace("פריטי דיווח:", "").strip()
            if m:
                score, a["he"] = sec_rate(m.group(1), items)
                if score < min(AI_MIN_SCORE, 4):
                    a["ai_keep"] = 0

    now_dt = datetime.now(timezone.utc)
    for model, until in (prev_meta.get("ai_exhausted") or {}).items():
        if now_dt.isoformat() < until:
            AI_STATE["exhausted"].add(model)
    paused_until = prev_meta.get("ai_paused_until") or ""
    paused = bool(paused_until) and now_dt.isoformat() < paused_until
    pend_cut = (now_dt - timedelta(hours=PENDING_HOURS)).isoformat()
    # its age was checked when it was found; waiting here must not make it "too old"
    retry = [p for p in prev_pending if p.get("first_seen", "") >= pend_cut and (p["ticker"] in WATCHLIST or topics.is_topic(p["ticker"]))]
    dropped = sum(1 for p in prev_pending if p.get("first_seen", "") < pend_cut)
    global FEEDBACK_BLOCK
    vote_stats = apply_votes(alerts, _parse_votes(os.environ.get("FEEDBACK", "")), learned)
    learned_now = False
    if not paused:
        try:
            learned_now = learn(learned, now_dt)
        except Exception as exc:  # noqa: BLE001 - learning must never stop the scan
            print(f"learning error: {type(exc).__name__}")
    FEEDBACK_BLOCK = feedback_block(learned)
    print(f"votes: {vote_stats['up']} up, {vote_stats['down']} down; rules in use: {len(learned.get('rules_en') or [])}"
          + ("; learned today" if learned_now else ""))
    ai_stats, unrated = classify(retry + scan.items, recent, paused=paused)
    reset = now_dt.replace(hour=QUOTA_RESET_UTC_HOUR, minute=15, second=0, microsecond=0)
    if reset <= now_dt:
        reset += timedelta(days=1)
    exhausted_until = {m: (prev_meta.get("ai_exhausted") or {}).get(m) or reset.isoformat() for m in AI_STATE["exhausted"]}
    if AI_STATE["daily_quota"]:
        paused_until = reset.isoformat()
    elif not paused:
        paused_until = ""
    unrated = unrated[-600:]
    rated = [it for it in retry + scan.items if it not in unrated]
    # macro and region chats: one more request, after the stocks had theirs
    topic_stats: dict = {}
    try:
        can_rate = bool(AI_API_KEY) and not paused and not AI_STATE["daily_quota"] and not AI_STATE["rate_limited"]
        if can_rate and AI_STATE["calls"]:
            time.sleep(15)  # free tiers allow only a few requests per minute
        found, topic_stats = topics.run(sys.modules[__name__], topic_state, scan, alerts, learned, can_rate,
                                        busy=False)
        rated += found
    except Exception as exc:  # noqa: BLE001 - the topics must never stop the scan
        print(f"topics error: {type(exc).__name__}")
    print(f"topics: {topic_stats.get('added', 0)} new, {topic_stats.get('waiting', 0)} were waiting, "
          f"{topic_stats.get('failed_searches', 0)} searches failed")
    translated = 0
    if ai_stats.get("ai_ok") and not paused_until and not AI_STATE["rate_limited"] and AI_STATE["calls"] < MAX_AI_CALLS_PER_RUN + 2:
        time.sleep(5)
        translated = translate_missing(alerts)

    # merge + prune
    now = datetime.now(timezone.utc).isoformat()
    next_id = max((a["id"] for a in alerts), default=0) + 1
    for it in rated:
        it.pop("sec_score", None)
        it.update(id=next_id, created_at=now, category_he=CATEGORY_HE.get(it.get("ai_category") or "", ""))
        next_id += 1
        alerts.append(it)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)).isoformat()
    final_stats: dict = {}
    if not paused_until:
        try:
            final_stats = final_check(alerts, learned)
        except Exception as exc:  # noqa: BLE001 - the last check must never stop the news
            print(f"final check error: {type(exc).__name__}")
    print(f"final check: {final_stats}")
    kept = sum(1 for it in rated if it.get("ai_keep", 1))
    alerts = trim(alerts, cutoff)
    for a in alerts:
        if not a.get("ai_keep", 1):
            a.pop("excerpt", None)
            a.pop("fh_summary", None)
    brief_stats = {}
    if not paused_until and not AI_STATE["rate_limited"] and not AI_STATE["daily_quota"]:
        try:
            time.sleep(5)
            brief_stats = add_briefs(alerts)
        except Exception as exc:  # noqa: BLE001 - the brief must never stop the scan
            print(f"brief error: {type(exc).__name__}")
    print(f"briefs: {brief_stats}")
    seen_cut = (datetime.now(timezone.utc) - timedelta(days=SEEN_DAYS)).isoformat()
    seen = {h: t for h, t in scan.seen.items() if t >= seen_cut}

    meta = {
        "last_run": now, "repo": os.environ.get("GITHUB_REPOSITORY", ""),
        "runs": int(prev_meta.get("runs", 0)) + 1, "deep_news": scan.deep_total, "news_failed": news_failed, "sec_failed": scan.sec_failed,
        "source_errors": scan.errors, "skipped_by_date": scan.stale, "finnhub": scan.fh if FINNHUB_API_KEY else "no key", "official": official_stats, "youtube": yt_stats,
        "votes": vote_stats, "topics": topic_stats or prev_meta.get("topics"),
        "watchlist": [{"t": t, "n": m["name"], "added": bool(m.get("added")), "sec": bool(m.get("cik"))} for t, m in WATCHLIST.items()], "learned": {"rules_he": learned.get("rules_he") or [], "at": learned.get("at"),
                                         "votes_used": learned.get("votes_used", 0)},
        "scan_seconds": round(time.time() - t0), "waiting_for_ai": len(unrated), "translated_old": translated,
        "ai_paused_until": paused_until or None, "ai_calls": AI_STATE["calls"], "briefs": brief_stats, "final_check": final_stats,
        "ai_exhausted": exhausted_until, "ai_errors": AI_STATE["errors"][-6:], "ai_models_used": sorted(AI_STATE["used"]),
        "ai_fail_streak": 0 if ai_stats.get("ai_ok") else int(prev_meta.get("ai_fail_streak", 0)) + 1, "dropped_unrated": dropped, **ai_stats,
    }

    # webhook (only what passed the filter; skipped on the very first run to avoid a flood)
    if WEBHOOK_URL and not first_run:
        fresh_cut = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
        for it in rated:
            if topics.is_topic(it["ticker"]) and (it.get("published") or "") < fresh_cut:
                continue  # the first scans fill the topic chats with the past day: no alert for those
            if it.get("ai_keep", 1):
                text = f"[{topics.label(it['ticker'])}] {it.get('he') or it['headline']}" + (f"\n{it['url']}" if it.get("url") else "")
                try:
                    requests.post(WEBHOOK_URL, json={"text": text}, timeout=10)
                except requests.RequestException:
                    pass

    # write the new site
    if args.out.exists():
        shutil.rmtree(args.out)
    shutil.copytree(args.site, args.out)
    (args.out / "alerts.enc").write_text(json.dumps(encrypt(key, json.dumps({"meta": meta, "alerts": alerts, "pending": unrated, "sources": sources_state, "learned": learned,
                    "cik_cache": cik_cache, "youtube": yt_state, "topics": topic_state}, ensure_ascii=False))))
    (args.out / "state.json").write_text(json.dumps(encrypt(key, json.dumps({"seen": seen}))))
    try:  # the arbitrage board must never stop the news scan
        import arbitrage
        arbitrage.run(args.prev, args.out, key, encrypt, decrypt)
    except Exception as exc:  # noqa: BLE001
        print(f"arbitrage error: {type(exc).__name__}")
        if (args.prev / "arb.enc").exists():
            shutil.copy(args.prev / "arb.enc", args.out / "arb.enc")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if FEEDBACK_TOKEN and repo:
        (args.out / "fb.enc").write_text(json.dumps(encrypt(key, json.dumps({"token": FEEDBACK_TOKEN, "repo": repo}))))
    if MAIL_REPO and MAIL_READ_TOKEN:  # the app reads the mails itself; the scan and its AI never see them
        (args.out / "mail.enc").write_text(json.dumps(encrypt(key, json.dumps({"token": MAIL_READ_TOKEN, "repo": MAIL_REPO}))))
    if os.environ.get("PAGES_CNAME"):
        (args.out / "CNAME").write_text(os.environ["PAGES_CNAME"].strip() + "\n")

    # counts only - no headlines in public logs
    print(f"new items: {len(scan.items)}, rated: {len(rated)}, shown: {kept}, filtered: {len(rated) - kept}, "
          f"waiting for AI: {len(unrated)}, dropped after {PENDING_HOURS}h: {dropped}, "
          f"source errors: {scan.errors}, AI ok: {ai_stats.get('ai_ok')}, total stored: {len(alerts)}")


if __name__ == "__main__":
    main()
