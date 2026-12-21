"""YouTube as a news source, through the official YouTube Data API (key in the YOUTUBE_API_KEY secret).

Three layers, all feeding the same AI filter as every other source:
  1. Financial news channels (CNBC, Bloomberg, Yahoo Finance...): every scan, newest uploads; a video counts for a
     company only when its title names the company.
  2. The company's own channel (earnings calls, investor days, launches, keynotes): about once an hour.
     The channel is found once by search and cached; a wrong guess is refused unless its name matches the company
     and it has a real audience. A line in the WATCHLIST secret can name it outright: yt:@handle or yt:UC...
  3. Interviews with executives anywhere on YouTube: one search per company per day.

The description of each video is kept and used as the text for the brief (YouTube gives no transcripts to others).
Daily quota (resets at midnight Pacific): 10,000 units and 100 searches; this module stays well under both.
Nothing here prints company names: the Actions log is public.
"""
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional

import requests

API = "https://www.googleapis.com/youtube/v3/"
NEWS_HANDLES = ["CNBC", "CNBCtelevision", "markets", "BloombergTech", "YahooFinance", "FoxBusiness", "Reuters"]
UNITS_CAP = 8000            # of the 10,000 daily units
SEARCH_CAP = 50             # searches a day (counted as 100 units each, the stricter of the two quota rules)
COMPANY_EVERY_MIN = 55      # own channel: about once an hour
INTERVIEW_EVERY_H = 23      # executives search: once a day per company
RESOLVE_PER_SCAN = 6        # channel lookups per scan (first days only)
INTERVIEWS_PER_SCAN = 3
RETRY_RESOLVE_DAYS = 7
MIN_SUBS = 10000
MAX_SUBS = 20_000_000       # a channel this big is a consumer entertainment channel, not company news
INTERVIEW_MIN_SUBS = 250_000  # interviews count only on established channels, not clip farms
INTERVIEW_MIN_SECONDS = 180   # no Shorts
OFFICIAL_TAIL = {"", "inc", "corp", "corporation", "co", "company", "group", "plc", "official", "news", "ir",
                 "investorrelations", "investors", "global", "worldwide", "usa", "us"}
SUFFIX = re.compile(r"\b(inc|corp|corporation|co|company|group|holdings?|plc|ltd|limited|sa|se|nv|ag|n\.v|s\.a)\b\.?", re.I)
GENERIC_TAIL = {"platforms", "networks", "enterprise", "energy", "chase", "solutions"}
EXEC_WORDS = re.compile(r"\b(ceo|cfo|chief executive|chief financial|chair(man|woman)?|founder|"
                        r"earnings call|investor day|keynote|fireside)\b", re.I)
JUNK_TITLE = re.compile(r"#shorts?\b|interview (question|prep|preparation|puzzle)|\bccn[ap]\b|tutorial|explained", re.I)


def official_name(title: str, names: List[str]) -> bool:
    """The channel's name is the company's name, plus at most a word like Inc, Official or News."""
    t = _squash(title)
    return any(t.startswith(_squash(n)) and t[len(_squash(n)):] in OFFICIAL_TAIL for n in names if _squash(n))


def _seconds(iso: str) -> int:
    m = re.match(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", iso or "")
    if not m:
        return 0
    d, h, mi, se = (int(x or 0) for x in m.groups())
    return ((d * 24 + h) * 60 + mi) * 60 + se


def _pt_day() -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=8)).strftime("%Y-%m-%d")


def core_name(name: str) -> str:
    return " ".join(SUFFIX.sub(" ", name).split()) or name


def _squash(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def names_for(ticker: str, meta: dict) -> List[str]:
    """How a company is written in a video title: its name without Inc/Corp, plus wire:~aliases."""
    core = core_name(meta.get("name", ""))
    out = {core}
    words = core.split()
    if len(words) > 1 and words[-1].lower() in GENERIC_TAIL and len(" ".join(words[:-1])) >= 4:
        out.add(" ".join(words[:-1]))  # "X Platforms" is "X" in a video title
    for spec in meta.get("sources", []):
        if spec.startswith("wire:") and "~" in spec:
            out.add(spec.split("~", 1)[1].replace("_", " "))
        elif spec.startswith("aka:"):
            out.add(spec[4:].replace("_", " "))
    return [n for n in out if len(n) >= 3]


def title_names(title: str, names: List[str]) -> bool:
    return any(re.search(r"(?<![A-Za-z0-9])" + re.escape(n) + r"(?![A-Za-z0-9])", title, re.I) for n in names)


class YouTube:
    def __init__(self, key: str, state: dict, scan, watchlist: Dict[str, dict], date_problem: Callable):
        self.key, self.scan, self.wl, self.date_problem = key, scan, watchlist, date_problem
        day = _pt_day()
        if state.get("day") != day:
            state.update(day=day, units=0, searches=0)
        state.setdefault("news", {})
        state.setdefault("company", {})
        state.setdefault("interview", {})
        self.st = state
        self.stats = {"news_videos": 0, "company_videos": 0, "interviews": 0, "added": 0, "errors": 0}

    # -- quota-aware calls -------------------------------------------------
    def _call(self, method: str, params: dict, search: bool = False) -> Optional[dict]:
        if self.st["units"] >= UNITS_CAP or (search and self.st["searches"] >= SEARCH_CAP):
            self.stats["quota_stop"] = True
            return None
        self.st["units"] += 100 if search else 1
        if search:
            self.st["searches"] += 1
        try:
            r = requests.get(API + method, params={**params, "key": self.key}, timeout=15)
        except requests.RequestException as exc:
            self.stats["errors"] += 1
            self.stats["last_error"] = type(exc).__name__
            return None
        if r.status_code != 200:
            self.stats["errors"] += 1
            self.stats["last_error"] = f"http_{r.status_code}"
            if r.status_code == 403 and "quota" in r.text.lower():
                self.st["units"] = UNITS_CAP  # Google says the day is used up: stop until tomorrow
            return None
        try:
            return r.json()
        except ValueError:
            self.stats["errors"] += 1
            return None

    @staticmethod
    def _uploads(channel_id: str) -> str:
        return "UU" + channel_id[2:] if channel_id.startswith("UC") else ""

    def _channel(self, **by) -> Optional[dict]:
        d = self._call("channels", {"part": "snippet,statistics", **by})
        items = (d or {}).get("items") or []
        if not items:
            return None
        c = items[0]
        return {"id": c["id"], "title": c["snippet"]["title"], "uploads": self._uploads(c["id"]),
                "subs": int(c.get("statistics", {}).get("subscriberCount") or 0)}

    def _recent(self, playlist: str, n: int) -> List[dict]:
        d = self._call("playlistItems", {"part": "snippet", "playlistId": playlist, "maxResults": n})
        out = []
        for it in (d or {}).get("items") or []:
            sn = it.get("snippet") or {}
            vid = (sn.get("resourceId") or {}).get("videoId")
            if vid and sn.get("title") not in ("Private video", "Deleted video"):
                out.append({"id": vid, "title": sn.get("title", ""), "desc": sn.get("description", ""),
                            "published": sn.get("publishedAt"), "channel": sn.get("channelTitle", "")})
        return out

    def _add(self, ticker: str, v: dict, layer: str) -> bool:
        if not self.scan.is_new(ticker, f"yt:{v['id']}"):
            return False
        try:
            pub = datetime.fromisoformat(str(v.get("published")).replace("Z", "+00:00"))
        except ValueError:
            pub = None
        problem = self.date_problem(pub)
        if problem:
            self.scan._skip(problem)
            return False
        self.scan.add(ticker, "news", f"YouTube · {v.get('channel') or 'YouTube'}", v["title"].strip(),
                      v.get("desc") or "", f"https://www.youtube.com/watch?v={v['id']}", pub)
        it = self.scan.items[-1]
        it["yt"] = layer
        desc = " ".join((v.get("desc") or "").split())
        if len(desc) >= 60:
            it["fh_summary"] = desc[:1500]  # the brief is written from the description
        self.stats["added"] += 1
        return True

    # -- layer 1: news channels --------------------------------------------
    def news(self) -> None:
        names = {t: names_for(t, m) for t, m in self.wl.items()}
        for h in NEWS_HANDLES:
            ch = self.st["news"].get(h)
            if not ch or not ch.get("uploads"):
                ch = self._channel(forHandle="@" + h)
                if not ch:
                    continue
                self.st["news"][h] = ch
            seed = self.scan.touch("__yt__", f"seed:{ch['id']}")  # first run: remember, do not flood
            for v in self._recent(ch["uploads"], 25):
                v["channel"] = v.get("channel") or ch["title"]
                for t, ns in names.items():
                    if title_names(v["title"], ns):
                        self.stats["news_videos"] += 1
                        if seed:
                            self.scan.is_new(t, f"yt:{v['id']}")
                        else:
                            self._add(t, v, "news")

    # -- layer 2: the company's own channel --------------------------------
    def _resolve(self, ticker: str, meta: dict) -> Optional[dict]:
        for spec in meta.get("sources", []):
            if spec.startswith("yt:"):
                ref = spec[3:]
                return self._channel(**({"forHandle": ref} if ref.startswith("@") else {"id": ref}))
        name = core_name(meta.get("name", ""))
        names = names_for("", meta)
        d = self._call("search", {"part": "snippet", "type": "channel", "q": name, "maxResults": 5}, search=True)
        ids = [i["snippet"]["channelId"] for i in (d or {}).get("items") or [] if i.get("snippet", {}).get("channelId")]
        if not ids:
            return None
        info = self._call("channels", {"part": "snippet,statistics", "id": ",".join(ids)})
        best = None
        for c in (info or {}).get("items") or []:
            title, subs = c["snippet"]["title"], int(c.get("statistics", {}).get("subscriberCount") or 0)
            if MIN_SUBS <= subs <= MAX_SUBS and official_name(title, names) and (not best or subs > best["subs"]):
                best = {"id": c["id"], "title": title, "uploads": self._uploads(c["id"]), "subs": subs}
        return best

    def company(self) -> None:
        now = datetime.now(timezone.utc)
        resolved = 0
        for t, meta in self.wl.items():
            c = self.st["company"].get(t) or {}
            manual = any(x.startswith("yt:") for x in meta.get("sources", []))
            if c.get("id") and not manual and not (official_name(c.get("title", ""), names_for(t, meta))
                                                   and MIN_SUBS <= c.get("subs", 0) <= MAX_SUBS):
                c = {"tried": c.get("tried") or now.isoformat()}  # an earlier guess that fails today's rule
                self.st["company"][t] = c
            if not c.get("id"):
                tried = c.get("tried")
                if tried and now - datetime.fromisoformat(tried) < timedelta(days=RETRY_RESOLVE_DAYS):
                    continue
                if resolved >= RESOLVE_PER_SCAN or self.st["searches"] >= SEARCH_CAP:
                    continue
                resolved += 1
                found = self._resolve(t, meta)
                c = {**(found or {}), "tried": now.isoformat()}
                self.st["company"][t] = c
                if not found:
                    continue
                for v in self._recent(c["uploads"], 15):  # seed: what is already there is not news
                    self.scan.is_new(t, f"yt:{v['id']}")
                c["last"] = now.isoformat()
                continue
            if c.get("last") and now - datetime.fromisoformat(c["last"]) < timedelta(minutes=COMPANY_EVERY_MIN):
                continue
            c["last"] = now.isoformat()
            for v in self._recent(c["uploads"], 10):
                v["channel"] = v.get("channel") or c.get("title", "")
                self.stats["company_videos"] += 1
                self._add(t, v, "company")

    # -- layer 3: executive interviews anywhere ----------------------------
    def interviews(self) -> None:
        now = datetime.now(timezone.utc)
        done = 0
        order = sorted(self.wl, key=lambda t: self.st["interview"].get(t, ""))
        for t in order:
            if done >= INTERVIEWS_PER_SCAN or self.st["searches"] >= SEARCH_CAP:
                break
            last = self.st["interview"].get(t)
            if last and now - datetime.fromisoformat(last) < timedelta(hours=INTERVIEW_EVERY_H):
                continue
            meta = self.wl[t]
            name = core_name(meta.get("name", ""))
            d = self._call("search", {"part": "snippet", "type": "video", "order": "date", "maxResults": 10,
                                      "relevanceLanguage": "en", "q": f'"{name}" CEO OR CFO OR "earnings call" OR "investor day"',
                                      "publishedAfter": (now - timedelta(hours=26)).strftime("%Y-%m-%dT%H:%M:%SZ")},
                           search=True)
            done += 1
            if d is None:
                continue
            self.st["interview"][t] = now.isoformat()
            ns = names_for(t, meta)
            cands = []
            for i in d.get("items") or []:
                sn, vid = i.get("snippet") or {}, (i.get("id") or {}).get("videoId")
                title = re.sub(r"&#39;|&quot;|&amp;", lambda m: {"&#39;": "'", "&quot;": '"', "&amp;": "&"}[m.group(0)],
                               sn.get("title", ""))
                if vid and title_names(title, ns) and EXEC_WORDS.search(title) and not JUNK_TITLE.search(title):
                    cands.append((vid, title, sn))
            if not cands:
                continue
            vids = self._call("videos", {"part": "contentDetails", "id": ",".join(c[0] for c in cands)}) or {}
            long_enough = {v["id"] for v in vids.get("items") or []
                           if _seconds((v.get("contentDetails") or {}).get("duration")) >= INTERVIEW_MIN_SECONDS}
            chans = self._call("channels", {"part": "statistics", "id": ",".join({c[2].get("channelId", "") for c in cands})}) or {}
            big = {c["id"] for c in chans.get("items") or []
                   if int((c.get("statistics") or {}).get("subscriberCount") or 0) >= INTERVIEW_MIN_SUBS}
            for vid, title, sn in cands:
                if vid not in long_enough or sn.get("channelId") not in big:
                    continue
                self.stats["interviews"] += 1
                self._add(t, {"id": vid, "title": title, "desc": sn.get("description", ""),
                              "published": sn.get("publishedAt"), "channel": sn.get("channelTitle", "")}, "interview")

    def run(self) -> dict:
        for step in (self.news, self.company, self.interviews):
            try:
                step()
            except Exception as exc:  # noqa: BLE001 - one broken layer must not stop the others or the scan
                self.stats["errors"] += 1
                self.stats["last_error"] = type(exc).__name__
        known = {t: c for t, c in self.st["company"].items() if c.get("id")}
        self.stats.update(units_today=self.st["units"], searches_today=self.st["searches"],
                          news_channels=len(self.st["news"]), company_channels=len(known))
        self.stats["company_found"] = {t: f"{c['title']} ({c['subs']:,})" for t, c in known.items()}
        self.stats["company_missing"] = sorted(t for t in self.wl if t not in known)
        return self.stats


def run(key: str, state: dict, scan, watchlist: Dict[str, dict], date_problem: Callable) -> dict:
    if not key:
        return {"status": "no key"}
    t0 = time.time()
    s = YouTube(key, state, scan, watchlist, date_problem).run()
    s["seconds"] = round(time.time() - t0)
    return s
