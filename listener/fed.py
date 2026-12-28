"""Official Federal Reserve news for the US macro chat, straight from the Fed's own feeds (federalreserve.gov/feeds).

- Policy releases (the FOMC statement, its minutes, the economic projections, any unscheduled monetary release) are always
  shown and never wait for the AI. The headline of a rate decision is read from the statement itself.
- Speeches, testimony and other Board releases go to the topic filter together with an excerpt of their text.
- Enforcement actions and orders about single small banks are left out.
"""

import calendar
import html as htmllib
import re
from datetime import datetime, timezone
from fractions import Fraction
from typing import Callable, List, Optional
from urllib.parse import urljoin

import feedparser
import requests

SITE = "https://www.federalreserve.gov"
FEEDS = ("press_monetary", "press_all", "speeches_and_testimony")
SOURCE = "Federal Reserve"
SKIP_KINDS = {"Enforcement Actions", "Orders on Banking Applications"}
ROUTINE = re.compile(r"discount rate meetings|tentative (meeting )?schedule|longer-run goals", re.I)  # monetary, yet rarely news
POLICY_TALK = re.compile(r"monetary policy|federal funds|policy rate|interest rates?|inflation|balance sheet|labor market", re.I)
TEXT_CHARS = 3500
TRIES = 3  # scans in which an unreadable policy release is tried again before it is shown with a plain headline

VERB = {"raise": ("העלה", "raises"), "increase": ("העלה", "raises"), "lower": ("הוריד", "cuts"), "reduce": ("הוריד", "cuts"),
        "decrease": ("הוריד", "cuts"), "maintain": ("הותיר", "holds"), "keep": ("הותיר", "holds"), "leave": ("הותיר", "holds")}


def _get(url: str, headers: dict) -> Optional[requests.Response]:
    try:
        r = requests.get(url, headers=headers, timeout=15)
        return r if r.status_code == 200 and r.content else None
    except requests.RequestException:
        return None


def paragraphs(page: bytes) -> List[str]:
    """The text of a Fed page, without the site's own banner."""
    text = page.decode("utf-8", "replace")
    start = text.find('id="article"')
    body = re.sub(r"(?is)<!--.*?-->|<(script|style|nav|footer)[^>]*>.*?</\1>", " ", text[start:] if start >= 0 else text)
    out = [" ".join(htmllib.unescape(re.sub(r"<[^>]+>", " ", p)).split()) for p in re.findall(r"(?is)<p[^>]*>(.*?)</p>", body)]
    out = [re.sub(r"^For release at .{4,40}?\bShare\b\s*", "", p) for p in out]  # the page leaves this line's tag open
    return [p for p in out if len(p) >= 40 and not p.startswith("For media inquiries")]


def _percent(s: str) -> str:
    """'3-3/4' -> '3.75'"""
    whole, _, frac = s.replace("\u2011", "-").partition("-")
    value = Fraction(whole) + (Fraction(frac) if frac else 0)
    return f"{float(value):.3f}".rstrip("0").rstrip(".")


NUM = r"\d+(?:[-\u2011]\d/\d+|/\d+)?"


def decision(text: str) -> Optional[dict]:
    """What the FOMC decided, in both languages, read from the statement; None when it is not worded as usual."""
    text = re.sub(r"\s+", " ", text)
    m = re.search(rf"decided to (\w+) the target range for the federal funds rate (?:by ({NUM}) percentage points? )?(?:to|at) ({NUM}) to ({NUM}) percent", text)
    if not m or m.group(1) not in VERB:
        return None
    he, en = VERB[m.group(1)]
    low, high = _percent(m.group(3)), _percent(m.group(4))
    step = _percent(m.group(2)) if m.group(2) else ""
    v = re.search(r"by a (\d+)\s*[\u2013-]\s*(\d+) vote", text)
    if en == "holds":
        out = {"he": f"הפד הותיר את הריבית ללא שינוי, בטווח של {low}% עד {high}%", "en": f"Fed holds rates at {low}%-{high}%"}
    else:
        out = {"he": f"הפד {he} את הריבית" + (f" ב-{step} נקודות אחוז" if step else "") + f", לטווח של {low}% עד {high}%",
               "en": f"Fed {en} rates" + (f" by {step} points" if step else "") + f" to {low}%-{high}%"}
    if v:
        against = int(v.group(2))
        out["he"] += " (פה אחד)" if not against else f" ({against} מתנגדים)" if against > 1 else " (מתנגד אחד)"
        out["en"] += f" ({v.group(1)}-{v.group(2)} vote)"
    return out


def _release(entry: dict, headers: dict) -> tuple:
    """(Hebrew headline, English headline, text, address) of a policy release. Empty text when the page could not be read."""
    title, url = entry["title"], entry["url"]
    page = _get(url, headers)
    paras = paragraphs(page.content) if page else []
    if re.search(r"issues FOMC statement", title, re.I):
        d = decision(" ".join(paras)) or {"he": "הפד פרסם את החלטת הריבית", "en": title}
        return d["he"], d["en"], " ".join(paras)[:TEXT_CHARS], url
    link = lambda pat: next((urljoin(SITE, h) for h in re.findall(r'href="([^"]+)"', page.text) if re.search(pat, h)), None) if page else None
    if re.search(r"^minutes of the federal open market committee", title, re.I):
        real = link(r"/fomcminutes\d+\.htm")
        full = _get(real, headers) if real else None
        # the minutes run to many pages: what the participants said about policy is the news in them
        said = [p for p in paragraphs(full.content) if re.search(r"participants?\b|members\b|voting against", p, re.I) and
                re.search(r"monetary policy|federal funds|target range", p, re.I)] if full else []
        return "הפד פרסם את פרוטוקול ישיבת הריבית: " + _dates(title), title, " ".join(said)[-TEXT_CHARS:], real or url
    if re.search(r"economic projections", title, re.I):
        return "הפד פרסם תחזיות כלכליות ותחזית ריבית מעודכנות (dot plot)", title, " ".join(paras)[:TEXT_CHARS], link(r"/fomcprojtabl\d+\.htm") or url
    return "", title, " ".join(paras)[:TEXT_CHARS], url


def _dates(title: str) -> str:
    """'Minutes of the ..., October 27-28, 2026' -> '27-28.10.2026'"""
    m = re.search(r"([A-Z][a-z]+) (\d+)(?:[-\u2013]([A-Z][a-z]+ )?(\d+))?, (\d{4})", title)
    if not m or m.group(1) not in list(calendar.month_name) or m.group(3):
        return title.split(",", 1)[-1].strip()
    days = m.group(2) + (f"-{m.group(4)}" if m.group(4) else "")
    return f"{days}.{list(calendar.month_name).index(m.group(1))}.{m.group(5)}"


def _speech_title(title: str, kind: str) -> str:
    who, _, what = title.partition(", ")
    return f"Fed's {who} ({kind.lower()}): {what}" if what else title


def collect(core, state: dict, is_seen: Callable[[str], bool], mark: Callable[[str], None]) -> tuple:
    """(items that are always shown, stories for the topic filter, feeds that failed)"""
    now, shown, stories, failed, met = datetime.now(timezone.utc), [], [], 0, set()
    tries = state.setdefault("fed_tries", {})
    for feed in FEEDS:
        r = _get(f"{SITE}/feeds/{feed}.xml", core.PAGE_HEADERS)
        if r is None:
            failed += 1
            continue
        for e in feedparser.parse(r.content).entries[:20]:
            url, title = (e.get("link") or "").strip(), " ".join((e.get("title") or "").split())
            kind = (e.get("tags") or [{}])[0].get("term") or ""
            st = e.get("published_parsed")
            pub = datetime.fromtimestamp(calendar.timegm(st), tz=timezone.utc) if st else None
            if not url or not title or url in met or kind in SKIP_KINDS or core._date_problem(pub) or is_seen(url):
                continue
            met.add(url)
            if kind == "Monetary Policy" and not ROUTINE.search(title):
                he, en, text, link = _release({"title": title, "url": url}, core.PAGE_HEADERS)
                if not text:
                    tries[url] = tries.get(url, 0) + 1
                    if tries[url] < TRIES:
                        continue
                tries.pop(url, None)
                mark(url)
                it = {"ticker": "@US", "kind": "news", "source": SOURCE, "fed": True, "headline": en, "summary": "", "url": link,
                      "published": pub.isoformat(), "first_seen": now.isoformat(), "ai_score": 5, "ai_keep": 1, "ai_category": "rates"}
                if he:
                    it["he"] = he
                if "projections" in title.lower() or not text:
                    it["brief_en"] = it["brief_he"] = ""  # tables: nothing to summarise, the link leads to them
                else:
                    it["fh_summary"] = text
                shown.append(it)
                continue
            page = _get(url, core.PAGE_HEADERS)
            paras = paragraphs(page.content) if page else []
            talk = [p for p in paras if POLICY_TALK.search(p)]
            text = " ".join(talk or paras)[:TEXT_CHARS]
            stories.append({"title": _speech_title(title, kind) if kind in ("Speech", "Testimony") else title, "url": url, "keys": [url],
                            "pub": pub, "topic": "@US", "outlets": {SOURCE}, "trusted": True, "seen": False, "fed": True, "text": text})
    return shown, stories, failed
