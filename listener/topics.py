"""Topic chats next to the stock chats: US macro, developed Asia, China, Europe. Official Fed news comes from fed.py.

Every scan reads a few Google News searches, keeps stories from established newsrooms (or ones that several outlets
carry), and sends the most covered unread ones to the AI in one request. The AI decides whether a story can move the
US stock market or a followed stock, and which one chat it belongs to.

listen.py hands itself over as `core`, so the AI quota, the "seen" list and the text helpers are shared. A story that
could not be rated (quota, network) is not marked as seen, so the next scan simply meets it again.
Nothing here names a followed stock: this file is public.
"""

import calendar
import re
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional
from urllib.parse import urlparse

import feedparser

# the key is stored where a stock item has its ticker; "@" can never be part of a real ticker
TOPICS: Dict[str, dict] = {
    "@US": {"tag": "US", "he": "מאקרו ארה\"ב", "en": "US macro"},
    "@ASIA": {"tag": "ASIA", "he": "אסיה המפותחת", "en": "Developed Asia"},
    "@CHINA": {"tag": "CN", "he": "סין", "en": "China"},
    "@EUROPE": {"tag": "EU", "he": "אירופה", "en": "Europe"},
}

PER_SCAN = 12              # one AI request
PER_TOPIC = 3              # each topic is sure of this many places in it, the rest goes to the most covered stories
MIN_BATCH = 4              # fewer waiting stories than this do not justify a request ...
MAX_WAIT_MIN = 60          # ... unless the last one was this long ago
BUSY_WAIT_MIN = 25         # while the one-time catch-up shares the quota, topics ask at most this often
WIDE_COVERAGE = 3          # outlets that make a story worth rating even without an established newsroom among them
RECENT_HOURS = 72
KEEP_FILTERED_SCORE = 3    # near misses stay in the filtered panel; clear noise is not stored at all

NEWSROOMS = ("reuters.com", "bloomberg.com", "wsj.com", "ft.com", "cnbc.com", "apnews.com", "nytimes.com", "washingtonpost.com",
             "economist.com", "marketwatch.com", "barrons.com", "axios.com", "politico.com", "politico.eu", "bbc.com", "bbc.co.uk",
             "cnn.com", "npr.org", "theguardian.com", "asia.nikkei.com", "scmp.com", "caixinglobal.com", "japantimes.co.jp",
             "yna.co.kr", "koreajoongangdaily.joins.com", "focustaiwan.tw", "channelnewsasia.com", "euronews.com", "dw.com",
             "france24.com", "theinformation.com", "semafor.com", "fortune.com", "businessinsider.com", "finance.yahoo.com",
             "investing.com", "investinglive.com", "aljazeera.com", "telegraph.co.uk", "thehill.com", "digitimes.com",
             "federalreserve.gov", "bls.gov", "bea.gov", "treasury.gov", "ustr.gov", "whitehouse.gov", "ecb.europa.eu",
             "bankofengland.co.uk", "ec.europa.eu", "boj.or.jp")
_TOP = "(site:reuters.com OR site:bloomberg.com OR site:cnbc.com OR site:wsj.com OR site:ft.com)"

QUERIES = [
    ("@US", '"Federal Reserve" OR FOMC OR "interest rates" OR "rate cut" OR "rate hike"'),
    ("@US", f'(Fed OR inflation OR CPI OR PCE OR payrolls OR jobless OR GDP OR "consumer confidence" OR "Treasury yields") {_TOP}'),
    ("@US", f'(tariffs OR "government shutdown" OR "White House" OR Congress OR "Wall Street" OR "oil prices") {_TOP}'),
    ("@ASIA", '"Bank of Japan" OR yen OR Nikkei OR "Bank of Korea" OR KOSPI OR "South Korea exports"'),
    ("@ASIA", f"(Japan OR Korea OR Taiwan OR Australia OR Singapore) {_TOP}"),
    ("@CHINA", 'China (tariffs OR "export controls" OR "trade talks" OR sanctions OR "rare earth" OR chips OR Taiwan)'),
    ("@CHINA", f'(China OR Beijing OR yuan OR PBOC OR "Hong Kong") {_TOP}'),
    ("@EUROPE", '"European Central Bank" OR "Bank of England" OR eurozone OR "EU tariffs" OR "STOXX 600" OR "Digital Markets Act"'),
    ("@EUROPE", f'(ECB OR eurozone OR EU OR Germany OR France OR UK OR Ukraine) {_TOP}'),
]

# an official act or actor, or the economy as a whole: without one of these, a headline about a company is that company's news
OFFICIAL = re.compile(
    r"\b(tariffs?|export (controls?|curbs?|ban|rules?|licen[cs]\w+)|curbs?|bans?|banned|sanction\w*|blacklist\w*|entity list|embargo|quotas?|"
    r"government|regulators?|ministry|commission|antitrust|congress|senate|white house|pentagon|commerce department|treasury|trump|xi|beijing|"
    r"washington|brussels|eu|court|law|bill|fed|fomc|ecb|boj|pboc|bank of (japan|korea|england)|inflation|gdp|exports|economy|"
    r"trade (deal|talks|war)|rare earths?|markets?|stocks|nikkei|kospi|hang seng|stoxx|s&p|nasdaq|dow)\b", re.I)


def _company_story(core, title: str) -> bool:
    """The headline names a followed company and nothing official: it belongs in that stock's chat, not in a region's."""
    head = re.sub(r"\s+-\s+[^-]{2,60}$", "", title)
    return not OFFICIAL.search(head) and any(core._title_names(t, m["name"]).search(head) for t, m in core.WATCHLIST.items() if len(m["name"]) > 2)


# kinds of page that never carry market news, on top of the general list in listen.py
JUNK = re.compile(
    r"(\bsavings (interest )?rates?\b|\bmortgage (and refinance )?(interest )?rates? today\b|\bcd rates\b|\bapy\b|\bcredit cards?\b|"
    r"\b(weekly|daily|price|technical) (forecast|analysis|outlook)\b|\b(xau|eur|gbp|aud|usd|nzd)/(usd|jpy|chf|cad|gbp)\b|"
    r"\bcricket\b|\bpsl\b|\bfootball\b|\bbitcoin price\b|\bhoroscope\b|\bcrossword\b|\bphotos?:|\bin pictures\b|\bopinion\b|\bpodcast\b|"
    r"\bexchange rate - \b|\bmarkets wrap\b|\bat close of trade\b|\bin \d* ?charts\b|^commentary:|\bwinners and losers\b|\bhow to thrive\b|"
    r"\bletters? to the editor\b|\bobituary\b|\brecipe\b)", re.I)
STRONG = re.compile(
    r"\b(fed|fomc|ecb|boj|pboc|bank of (japan|korea|england)|rates?|inflation|cpi|pce|payrolls|jobless|jobs report|gdp|recession|"
    r"tariffs?|export (controls?|curbs?|ban)|sanctions?|rare earths?|chips?|semiconductors?|trade (deal|talks|war)|yields?|stimulus|"
    r"intervention|shutdown|antitrust|stocks|markets|strikes?|war|ceasefire|missiles?|military|invasion|blockade|plunges?|surges?|slumps?|tumbles?|oil|opec)\b", re.I)
# a word that can turn a story around, on top of listen.py's list: a headline that brings one in is read again
TURN = {"cuts", "hike", "hiked", "hold", "holds", "held", "pause", "paused", "impose", "imposed", "exempt", "exempted", "agree", "agreed",
        "deal", "sign", "signed", "veto", "vetoed", "reverse", "reversed", "strike", "struck", "invade", "intervene", "intervened",
        "surge", "surged", "plunge", "plunged", "slump", "unexpectedly", "surprise", "wins", "fire", "fired", "nominate", "nominated"}

CATEGORY_HE = {"rates": "ריבית ובנקים מרכזיים", "inflation": "אינפלציה", "jobs": "שוק העבודה", "growth": "צמיחה ופעילות",
               "trade": "סחר ומכסים", "chips": "שבבים ובקרת ייצוא", "policy": "מדיניות ורגולציה", "geopolitics": "גאופוליטיקה",
               "currency": "מטבעות", "energy": "אנרגיה", "markets": "תנועת שווקים"}

PROMPT = """You are the macro news filter for a professional institutional investor in US-listed large-cap stocks.
You get numbered headlines from world news. He reads four chats:
 @US = US macro: the Federal Reserve, interest rates, inflation, jobs, growth, Treasury yields, fiscal and trade policy that is not about one region. Also a global shock that moves US markets and belongs to none of the other chats (the Middle East, Latin America, OPEC).
 @ASIA = developed Asia: Japan, South Korea, Taiwan, Singapore, Australia.
 @CHINA = everything about China and Hong Kong and the US-China dynamic: tariffs, export controls, chips, rare earths, sanctions, Taiwan tension, Chinese economy and policy.
 @EUROPE = the euro area, the EU, the UK, Switzerland and the Nordics: ECB, Bank of England, EU regulation of US companies, energy, the war in Ukraine as far as it moves markets.
Only one kind of story may reach him: an act of a government, a central bank or a regulator, an official economic figure, a military or energy event, or a large market move, that can plausibly move the US stock market, a major US sector or a stock on his WATCHLIST below. He complains that much of what he gets is unrelated. When in doubt, reject.
Your training data is older than these headlines. Never reject or correct a headline because an office holder, a rate level, an index level or an event differs from what you remember.

Return JSON only:
{"results":[{"i":<n>,"topic":"@US"|"@ASIA"|"@CHINA"|"@EUROPE"|"none","score":1-5,"subject":"official|economy|market|geopolitics|company|other","category":"<rates|inflation|jobs|growth|trade|chips|policy|geopolitics|currency|energy|markets>","affects":["<TICKER>"],"duplicate":true|false,"he":"..."}]}

topic: the ONE chat where the story belongs. US-China stories go to @CHINA. A story about one company is "none", wherever it happens and also when the company is on the WATCHLIST: he has a separate chat for each stock. Oracle, Tesla or Nvidia doing business, cutting jobs, selling, building or being sued in China is company news and not China news. Only an official act aimed at a company or an industry (an export ban, a tariff, sanctions, an antitrust ruling) belongs here.
subject: what the headline is about. official = an act or a statement of a government, central bank or regulator; economy = an official figure; market = an index, bond, currency or commodity move; geopolitics = war, military or diplomacy; company = one company's own affairs, whatever the country.
score, by the effect on US stocks and never by how dramatic the headline sounds:
 5 = a new fact that moves the whole market or a major sector: a rate decision, or a clear change of policy signal, by the Fed, the ECB or the Bank of Japan; the actual figure of a top US release (CPI, PCE, payrolls, GDP); tariffs, export controls or sanctions announced, imposed, struck down or removed; a trade deal signed or collapsed; a change of Fed chair or a concrete step against the Fed's independence; a military escalation or an energy shock that hits markets; currency intervention.
 4 = a new fact with a clear, nameable channel to US stocks: a Fed governor or president giving a new view on rates; a second-tier US release that clearly surprised; major Chinese, Japanese, Korean, Taiwanese or euro-area data that surprised (for example chip exports); a formal EU action against a large US company; a concrete step in a pending tariff or chip rule; a fall or rise of about 2% or more in a major foreign index, or a sharp currency or bond move, with its cause; a policy that directly hits a WATCHLIST stock.
 3 = relevant background without a new fact: previews and week-ahead pieces, repeated positions of politicians, polls.
 2 = a routine daily market report (stocks slip, yields edge up, the dollar holds, oil falls on inventories), a strategist's or a bank's forecast, reactions to an event he was already told of, a country outside these areas, local politics, small data, small index moves, items on currencies or gold without a new cause, explainers, opinion, history.
 1 = not financial, consumer finance, sport, crime, promotion.
A politician repeating a known position is 3 at most; an order, a signature, a vote, a ruling or a named date is what makes it 4 or 5.
A story that is old by its own wording relative to TODAY scores 1.
affects: tickers from the WATCHLIST that this story directly touches through a channel you could state in one sentence (at most 5, the most affected first). Only tickers that appear in the WATCHLIST. A story that moves the whole market equally gets [].
duplicate: judge by EVENT, not by wording. True when a RECENT headline, or an earlier item in this list, already told him of the same event, also when the outlet, the angle or a detail differs, and also when it is the market's reaction, an analysis, an explainer or one more quote from it: ten headlines about the same Fed minutes or the same tariff are one event. False when the event itself moved on: decided, signed, reversed, blocked, a new figure or a new date. A new monthly or weekly release is a new event.
An item whose Source is "Federal Reserve" is the Fed's own speech, testimony or release; its Excerpt is taken from the text. Score it by what the excerpt says about rates, inflation, the balance sheet or large-bank capital: a new or changed view by the chair is 5, by another governor 4; a rule that materially changes capital for the largest US banks is 4; ceremonial remarks, payments, community and consumer topics are 1-2. Its "he" names the speaker and the main point made.
he: only when score >= {MIN} and not duplicate and topic is not "none": one natural Hebrew headline (up to ~16 words) that states the fact with its key number. Company names and tickers in English, numbers as digits. Do not add an effect that the headline does not state. Otherwise "".
Return JSON only."""


def is_topic(ticker: str) -> bool:
    return str(ticker or "").startswith("@")


def label(ticker: str) -> str:
    return TOPICS[ticker]["en"] if ticker in TOPICS else str(ticker)


def _published(e) -> Optional[datetime]:
    st = e.get("published_parsed") or e.get("updated_parsed")
    return datetime.fromtimestamp(calendar.timegm(st), tz=timezone.utc) if st else None


def _trusted(href: str) -> bool:
    host = (urlparse(href or "").hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in NEWSROOMS)


def _same(core, a: str, b: str, thresh: float) -> bool:
    """The same story: most words of the LONGER headline are shared (so "Fed expected to cut rates" does not swallow
    "Fed cuts rates by 50 points"), and `a` brings in no word that turns the story around."""
    wa, wb = core._words(a), core._words(b)
    if min(len(wa), len(wb)) < 3 or len(wa & wb) / max(len(wa), len(wb)) < thresh:
        return False
    return not ((wa - wb) & (core.OUTCOME | TURN))


def collect(core, seen_key) -> tuple:
    """Stories from all the searches, one per event, with the number of outlets that carry each. Also: failed searches."""
    stories, failed, ids = [], 0, set()
    for topic, q in QUERIES:
        url = "https://news.google.com/rss/search?q=" + urllib.parse.quote(q + " when:1d") + "&hl=en-US&gl=US&ceid=US:en"
        resp = core._get(url)
        if resp is None:
            failed += 1
            continue
        for e in feedparser.parse(resp.content).entries[:100]:
            title, link = (e.get("title") or "").strip(), e.get("link") or ""
            key = e.get("id") or link
            if not title or key in ids:
                continue
            ids.add(key)
            pub = _published(e)
            if core._date_problem(pub) or core._stated_date_too_old(f"{title} {link}"):
                continue
            if JUNK.search(title) or core._is_junk({"headline": title, "source": ""}):
                continue
            if _company_story(core, title):
                continue
            src = e.get("source") or {}
            one = {"title": title, "url": link, "keys": [key], "pub": pub, "topic": topic, "outlets": {src.get("title") or ""},
                   "trusted": _trusted(src.get("href")), "seen": seen_key(key)}
            same = next((s for s in stories if _same(core, title, s["title"], 0.55)), None)
            if same is None:
                stories.append(one)
                continue
            same["outlets"] |= one["outlets"]
            same["keys"].append(key)
            same["seen"] = same["seen"] or one["seen"]
            if one["trusted"] and not same["trusted"]:  # show the established newsroom's version
                same.update(title=title, url=link, pub=pub, trusted=True)
        time.sleep(0.5)
    return stories, failed


def _rank(s: dict) -> float:
    return min(len(s["outlets"]), 8) + (2 if s["trusted"] else 0) + (3 if STRONG.search(s["title"]) else 0)


def _worth_rating(s: dict) -> bool:
    return len(s["outlets"]) >= WIDE_COVERAGE or (s["trusted"] and bool(STRONG.search(s["title"])))


def choose(core, stories: List[dict]) -> List[dict]:
    """The batch for this scan: a few sure places for each topic, then the most covered of what is left. A headline close
    to one already in the batch waits for the next scan, where the AI can compare it with what was delivered."""
    ranked = sorted(stories, key=lambda s: (_rank(s), s["pub"]), reverse=True)
    out: List[dict] = []

    def take(pool: List[dict], room: int) -> None:
        for s in pool:
            if room <= 0 or len(out) >= PER_SCAN:
                return
            if s not in out and not core._near_dup(s["title"], [x["title"] for x in out], "", 0.4):
                out.append(s)
                room -= 1

    for t in TOPICS:
        take([s for s in ranked if s["topic"] == t], PER_TOPIC)
    take(ranked, PER_SCAN)
    return out


def _feedback(core, learned: dict) -> str:
    """The investor's votes on topic items. They stay apart from the votes on company news, where other rules hold."""
    ex = [e for e in learned.get("examples", []) if is_topic(e.get("t"))]
    no, yes = [e for e in ex if e["v"] == -1][-12:], [e for e in ex if e["v"] == 1][-8:]
    if not no and not yes:
        return ""
    line = lambda e: f"- {e['t']}: {e['h']}" + core._why(e).replace(core.REASONS["notabout"], "does not affect US stocks")
    parts = ["\n\nTHE INVESTOR'S OWN VOTES on earlier items. Follow them where they conflict with the rules above, but only for items "
             "to which the same reason applies, never just because the subject is the same."]
    if no:
        parts.append("He did NOT want:\n" + "\n".join(map(line, no)))
    if yes:
        parts.append("He DID want:\n" + "\n".join(map(line, yes)))
    return "\n\n".join(parts)


def run(core, state: dict, scan, alerts: List[dict], learned: dict, may_rate: bool, busy: bool) -> tuple:
    """One step. Returns (items to add to the board, stats for the app). `state` is kept, encrypted, between scans."""
    official, speeches, fed_failed = [], [], None
    try:  # policy releases are shown even when the AI is out of quota
        import fed
        official, speeches, fed_failed = fed.collect(core, state, lambda u: core.seen_hash("@fed", u) in scan.seen,
                                                     lambda u: scan.is_new("@fed", u))
    except Exception as exc:  # noqa: BLE001 - the Fed's feeds must never stop the news
        print(f"fed error: {type(exc).__name__}")
    print(f"fed: {len(official)} releases, {len(speeches)} to rate, {fed_failed} feeds failed")
    items, stats = _rate(core, state, scan, alerts + [dict(o, created_at=o["first_seen"]) for o in official], learned, may_rate, busy, speeches)
    stats["fed_failed"] = fed_failed
    stats["added"] += len(official)
    return official + items, stats


def _rate(core, state: dict, scan, alerts: List[dict], learned: dict, may_rate: bool, busy: bool, speeches: List[dict]) -> tuple:
    now = datetime.now(timezone.utc)
    since = (now - timedelta(hours=RECENT_HOURS)).isoformat()
    state["rated"] = [r for r in state.get("rated", []) if r["at"] >= since][-800:]
    stats = {"list": [{"t": t, "tag": m["tag"], "he": m["he"], "en": m["en"]} for t, m in TOPICS.items()],
             "last_rated": state.get("last_rated"), "waiting": 0, "added": 0, "failed_searches": 0}
    if not may_rate:
        return [], stats
    waited = (now - datetime.fromisoformat(state["last_rated"])).total_seconds() / 60 if state.get("last_rated") else 1e9
    if busy and waited < BUSY_WAIT_MIN:
        return [], stats

    known = lambda key: core.seen_hash("@topics", f"rss:{key}") in scan.seen
    stories, stats["failed_searches"] = collect(core, known)
    told = [r["h"] for r in state["rated"]]
    fresh = [s for s in stories if not s["seen"] and _worth_rating(s)
             and not any(_same(core, s["title"], h, 0.7) for h in told)]
    stats["waiting"] = len(fresh)
    if not speeches and (not fresh or (len(fresh) < MIN_BATCH and waited < MAX_WAIT_MIN)):
        return [], stats
    batch = (speeches[:PER_TOPIC] + choose(core, fresh))[:PER_SCAN]  # the Fed first: a news report of the same speech is then the repeat

    recent: Dict[str, List[str]] = {}
    for a in reversed(alerts):
        if is_topic(a.get("ticker")) and a.get("ai_keep", 1) and (a.get("created_at") or "") >= since:
            recent.setdefault(a["ticker"], []).append(a["headline"])
    user = (f"TODAY (UTC): {now:%Y-%m-%d %H:%M}\n\nWATCHLIST:\n" + "; ".join(f"{t} = {m['name']}" for t, m in core.WATCHLIST.items())
            + "\n\nITEMS:\n" + "\n".join(f"[{n}] Published: {s['pub']:%Y-%m-%d %H:%M} | Headline: {s['title']} | Outlets: {len(s['outlets'])}"
                                         + (f" | Source: Federal Reserve | Excerpt: {s['text'][:1500]}" if s.get("fed") else "")
                                         for n, s in enumerate(batch))
            + "\n\nRECENT headlines already delivered:\n"
            + ("\n".join(f"{t}: " + " || ".join(h[:20]) for t, h in recent.items()) or "(none)"))
    out = core.ai_call(user, system=PROMPT.replace("{MIN}", str(core.AI_MIN_SCORE)) + _feedback(core, learned))
    results = {}
    for r in (out or {}).get("results") or [] if isinstance((out or {}).get("results"), list) else []:
        try:
            results[int(r.get("i"))] = r
        except (TypeError, ValueError, AttributeError):
            pass
    if not results:
        return [], stats  # nothing was marked as seen: the next scan meets the same stories again
    state["last_rated"] = stats["last_rated"] = now.isoformat()

    items = []
    for n, s in enumerate(batch):
        r = results.get(n)
        if r is None:
            continue
        for key in s["keys"]:
            scan.is_new("@fed", key) if s.get("fed") else scan.is_new("@topics", f"rss:{key}")
        state["rated"].append({"h": s["title"], "at": now.isoformat()})
        try:
            score = max(1, min(5, int(r.get("score", 2))))
        except (TypeError, ValueError):
            score = 2
        company = not s.get("fed") and str(r.get("subject") or "").lower().strip() == "company"
        topic, dup = str(r.get("topic") or "").strip().upper(), r.get("duplicate", False) in (True, "true", 1)
        if topic not in TOPICS or dup or score < min(KEEP_FILTERED_SCORE, core.AI_MIN_SCORE):
            continue
        keep = score >= core.AI_MIN_SCORE and not company
        cat = "off_topic" if company else str(r.get("category") or "").lower().strip()
        it = {"ticker": topic, "kind": "news", "source": "News Wire", "headline": s["title"], "summary": "", "url": s["url"],
              "published": s["pub"].isoformat(), "first_seen": now.isoformat(), "ai_score": score, "ai_keep": 1 if keep else 0,
              "ai_category": cat if cat in core.CATEGORY_HE else "other"}
        if s.get("fed"):
            it.update(source="Federal Reserve", fed=True, fh_summary=s["text"])
        he = str(r.get("he") or "").strip()
        if keep and he:
            it["he"] = he[:200]
        named = r.get("affects") if isinstance(r.get("affects"), list) else []
        named = [t for t in dict.fromkeys(str(x).strip().upper() for x in named) if t in core.WATCHLIST][:5]
        if named:
            it["affects"] = named
        items.append(it)
    stats["added"] = sum(it["ai_keep"] for it in items)
    return items, stats
