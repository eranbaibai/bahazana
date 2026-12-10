#!/usr/bin/env python3
"""Builds the static site for "בהאזנה" (GitHub Pages).

    DESK_PASSWORD='...' python tools/build_site.py --dashboard export.html

Writes site/: index.html (no data), app.enc (the dashboard content, AES-256-GCM encrypted with
the password), crypto.json (salt + iterations), manifest and icons. The password is never written.
Run it again whenever there is a new dashboard export; keep the same password as the DESK_PASSWORD secret.
"""

import argparse
import base64
import hashlib
import json
import os
import secrets
import sys
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dashboard  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PBKDF2_ITER = 310_000


def derive_key(password: str, salt: bytes, iterations: int = PBKDF2_ITER) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations, dklen=32)


def encrypt(key: bytes, text: str) -> dict:
    iv = secrets.token_bytes(12)
    ct = AESGCM(key).encrypt(iv, text.encode("utf-8"), None)
    return {"iv": base64.b64encode(iv).decode(), "ct": base64.b64encode(ct).decode()}


def decrypt(key: bytes, obj: dict) -> str:
    return AESGCM(key).decrypt(base64.b64decode(obj["iv"]), base64.b64decode(obj["ct"]), None).decode("utf-8")


APP_JS = r"""
(function () {
  "use strict";
  var KEY_STORE = "bahazana.key", SEEN_STORE = "bahazana.lastSeen";
  var POLL_MS = 90000, STALE_MIN = 35;
  var te = new TextEncoder(), td = new TextDecoder();
  var key = null, lastId = 0, prevSeen = 0, firstLoad = true, newUnread = 0, filteredToday = 0;
  var baseTitle = document.title, lastLiveDate = {}, meta = {};
  var dateFmt = new Intl.DateTimeFormat("he-IL", { day: "numeric", month: "long", year: "numeric" });
  var timeFmt = new Intl.DateTimeFormat("he-IL", { hour: "2-digit", minute: "2-digit" });
  var store = {
    get: function (k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
    set: function (k, v) { try { localStorage.setItem(k, v); } catch (e) {} },
    del: function (k) { try { localStorage.removeItem(k); } catch (e) {} }
  };
  function b64d(s) { return Uint8Array.from(atob(s), function (c) { return c.charCodeAt(0); }); }
  function b64e(buf) { var s = "", u = new Uint8Array(buf); for (var i = 0; i < u.length; i++) s += String.fromCharCode(u[i]); return btoa(s); }
  function getJSON(u) {
    return fetch(u + "?t=" + Date.now(), { cache: "no-store" }).then(function (r) {
      if (!r.ok) throw new Error("HTTP " + r.status); return r.json();
    });
  }
  function el(tag, cls, text) { var n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; }

  function derive(pw) {
    return getJSON("crypto.json").then(function (c) {
      return crypto.subtle.importKey("raw", te.encode(pw), "PBKDF2", false, ["deriveKey"]).then(function (base) {
        return crypto.subtle.deriveKey({ name: "PBKDF2", salt: b64d(c.salt), iterations: c.iter, hash: "SHA-256" },
          base, { name: "AES-GCM", length: 256 }, true, ["decrypt"]);
      });
    });
  }
  function dec(obj) {
    return crypto.subtle.decrypt({ name: "AES-GCM", iv: b64d(obj.iv) }, key, b64d(obj.ct)).then(function (p) { return td.decode(p); });
  }

  /* ---------------- login ---------------- */
  var login = document.getElementById("login"), form = document.getElementById("login-form");
  var pwInput = document.getElementById("login-pw"), err = document.getElementById("login-err");
  var remember = document.getElementById("login-remember"), btn = document.getElementById("login-btn");

  function showLogin(msg) { login.hidden = false; err.textContent = msg || ""; btn.disabled = false; pwInput.focus(); }

  form.addEventListener("submit", function (ev) {
    ev.preventDefault();
    btn.disabled = true; err.textContent = "פותח...";
    derive(pwInput.value).then(function (k) {
      key = k;
      return unlock().then(function () {
        if (remember.checked) crypto.subtle.exportKey("raw", k).then(function (raw) { store.set(KEY_STORE, b64e(raw)); });
      });
    }).catch(function (e) {
      key = null;
      showLogin(e && e.name === "OperationError" ? "סיסמה שגויה" : "לא ניתן לטעון: " + (e && e.message || e));
    });
  });

  function unlock() {
    return getJSON("app.enc").then(dec).then(function (html) {
      document.getElementById("artifact-root").innerHTML = html;
      login.hidden = true;
      if (typeof initWaUI === "function") initWaUI();
      prevSeen = parseInt(store.get(SEEN_STORE) || "0", 10) || 0;
      setupToolbar();
      poll();
    });
  }

  var saved = store.get(KEY_STORE);
  if (saved) {
    crypto.subtle.importKey("raw", b64d(saved), { name: "AES-GCM" }, true, ["decrypt"]).then(function (k) {
      key = k; return unlock();
    }).catch(function () { store.del(KEY_STORE); key = null; showLogin(""); });
  } else { showLogin(""); }

  /* ---------------- toolbar ---------------- */
  var subtitle, filterCount, scanLink;
  function setupToolbar() {
    subtitle = document.querySelector(".wa-app-subtitle");
    var icons = document.querySelector(".wa-sidebar-header .wa-header-icons");
    if (!icons) return;
    icons.removeAttribute("aria-hidden"); icons.innerHTML = ""; icons.classList.add("wa-live-tools");

    var fb = el("button", "wa-live-btn"); fb.type = "button"; fb.title = "הצגת ידיעות שה-AI סינן";
    fb.innerHTML = '<svg viewBox="0 0 24 24"><path d="M3 5h18l-7 8.5V19l-4 2v-7.5z"/></svg>';
    filterCount = el("span", "wa-live-count", "0"); fb.appendChild(filterCount);
    fb.addEventListener("click", function () {
      var on = document.body.classList.toggle("show-filtered"); fb.classList.toggle("is-on", on);
    });

    scanLink = el("a", "wa-live-btn"); scanLink.title = "סריקה עכשיו (נפתח ב-GitHub)"; scanLink.target = "_blank"; scanLink.rel = "noopener";
    scanLink.innerHTML = '<svg viewBox="0 0 24 24"><path d="M17.65 6.35A7.96 7.96 0 0 0 12 4a8 8 0 1 0 7.73 10h-2.08A6 6 0 1 1 12 6c1.66 0 3.14.69 4.22 1.78L13 11h7V4z"/></svg>';
    scanLink.style.display = "none";

    var lo = el("button", "wa-live-btn"); lo.type = "button"; lo.title = "יציאה (שכחת הסיסמה במכשיר)";
    lo.innerHTML = '<svg viewBox="0 0 24 24"><path d="M10 17l1.4-1.4-2.6-2.6H20v-2H8.8l2.6-2.6L10 7l-5 5zM4 5h8V3H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h8v-2H4z"/></svg>';
    lo.addEventListener("click", function () {
      if (!confirm("לצאת? בכניסה הבאה תתבקש הסיסמה.")) return;
      store.del(KEY_STORE); location.reload();
    });
    icons.appendChild(fb); icons.appendChild(scanLink); icons.appendChild(lo);
  }

  function setStatus() {
    if (!subtitle) return;
    var parts = [], bad = false;
    if (meta.last_run) {
      var t = new Date(meta.last_run), ago = Math.round((Date.now() - t.getTime()) / 60000);
      if (ago > STALE_MIN) { parts.push("הסריקה האחרונה לפני " + ago + " דק׳"); bad = true; }
      else parts.push("סריקה אחרונה " + timeFmt.format(t));
    } else { parts.push("ממתין לסריקה הראשונה"); }
    parts.push(meta.ai_ok ? "סינון AI פעיל" : "AI לא פעיל");
    if (filteredToday) parts.push("סוננו " + filteredToday);
    subtitle.textContent = parts.join(" · ");
    subtitle.title = "מודל: " + (meta.ai_label || "-");
    subtitle.classList.toggle("is-offline", bad || !meta.ai_ok);
    if (scanLink && meta.repo) { scanLink.href = "https://github.com/" + meta.repo + "/actions/workflows/listen.yml"; scanLink.style.display = ""; }
  }

  /* ---------------- messages ---------------- */
  function selectedTicker() { var s = document.querySelector(".wa-contact-item.is-selected"); return s ? s.getAttribute("data-ticker") : null; }

  function bumpContact(a, when, countUnread) {
    var item = document.querySelector('.wa-contact-item[data-ticker="' + a.ticker + '"]');
    if (!item) return;
    var pv = item.querySelector(".wa-contact-preview"); if (pv) pv.textContent = a.headline;
    var tm = item.querySelector(".wa-contact-time"); if (tm) tm.textContent = timeFmt.format(when);
    item.setAttribute("data-fresh", "true");
    var cat = item.getAttribute("data-cat") || "";
    if (cat.indexOf("filings") === -1) item.setAttribute("data-cat", (cat + " filings").trim());
    item.setAttribute("data-status", "עדכון אחרון " + timeFmt.format(when) + " · " + (a.category_he || a.source || ""));
    if (countUnread && selectedTicker() !== a.ticker) {
      item.classList.add("has-unread");
      var badge = item.querySelector(".wa-unread-badge");
      if (!badge) { badge = el("span", "wa-unread-badge", "0"); item.querySelector(".wa-contact-bottom").appendChild(badge); }
      var hidden = badge.hasAttribute("hidden") || badge.style.display === "none";
      badge.textContent = String((hidden ? 0 : (parseInt(badge.textContent, 10) || 0)) + 1);
      badge.removeAttribute("hidden"); badge.style.display = "";
      newUnread++;
    }
    var list = item.parentNode;
    if (list && list.firstElementChild !== item) list.insertBefore(item, list.firstElementChild);
  }

  function addMessage(a) {
    var thread = document.querySelector('.wa-thread[data-thread="' + a.ticker + '"]');
    if (!thread) return;
    var keep = a.ai_keep === null || a.ai_keep === undefined || a.ai_keep === 1;
    var when = new Date(a.created_at), day = dateFmt.format(when);
    if (!keep && when.toDateString() === new Date().toDateString()) filteredToday++;
    if (keep) {
      var empty = thread.querySelector(".wa-encryption-chip");
      if (empty && /אין עדכונים עדיין/.test(empty.textContent)) empty.remove();
      if (lastLiveDate[a.ticker] !== day) { thread.appendChild(el("div", "wa-date-chip", "עדכונים חיים · " + day)); lastLiveDate[a.ticker] = day; }
    }
    var art = el("article", "wa-msg wa-msg--in wa-msg--live" + (keep ? "" : " wa-msg--filtered"));
    var sender = el("div", "wa-msg-sender" + (a.kind === "sec" ? " wa-msg-sender--filing" : ""));
    var name = el("span", null, a.kind === "sec" ? "דיווח SEC" : (a.source || "חדשות"));
    if (keep) name.appendChild(el("span", "wa-live-dot"));
    sender.appendChild(name);
    var tag = a.category_he || (a.kind === "sec" ? "SEC EDGAR" : "חדשות");
    if (a.ai_score) tag += " · " + a.ai_score + "/5";
    if (!keep) tag = "סונן · " + tag;
    sender.appendChild(el("span", "wa-msg-tag", tag));
    art.appendChild(sender);
    art.appendChild(el("p", "wa-msg-text", a.headline));
    if (a.summary) art.appendChild(el("div", "wa-msg-text wa-live-summary", a.summary));
    if (a.url && /^https?:\/\//i.test(a.url)) {
      var ln = el("a", "wa-live-link", "פתיחת המקור ↗"); ln.href = a.url; ln.target = "_blank"; ln.rel = "noopener noreferrer"; art.appendChild(ln);
    }
    var m = el("div", "wa-msg-meta"); m.appendChild(el("span", null, timeFmt.format(when))); art.appendChild(m);
    thread.appendChild(art);
    if (!keep) { if (filterCount) filterCount.textContent = String(parseInt(filterCount.textContent, 10) + 1); return; }
    bumpContact(a, when, a.id > prevSeen);
    if (!thread.hasAttribute("hidden")) { var vp = document.getElementById("wa-threads-viewport"); if (vp) vp.scrollTop = vp.scrollHeight; }
  }

  document.addEventListener("click", function (ev) {
    if (ev.target.closest && ev.target.closest(".wa-contact-item")) { newUnread = 0; document.title = baseTitle; }
  });

  function poll() {
    getJSON("alerts.enc").then(dec).then(function (txt) {
      var d = JSON.parse(txt);
      meta = d.meta || {};
      (d.alerts || []).forEach(function (a) { if (a.id > lastId) { addMessage(a); lastId = a.id; } });
      store.set(SEEN_STORE, String(lastId));
      firstLoad = false;
      document.title = newUnread > 0 ? "(" + newUnread + ") " + baseTitle : baseTitle;
      setStatus();
    }).catch(function (e) {
      if (String(e && e.message).indexOf("404") !== -1) { meta = {}; setStatus(); }
      else if (subtitle) { subtitle.textContent = "לא ניתן לטעון עדכונים · ננסה שוב"; subtitle.classList.add("is-offline"); }
    }).finally(function () { setTimeout(poll, POLL_MS); });
  }
  document.addEventListener("visibilitychange", function () { if (!document.hidden && key) poll(); });
})();
"""

EXTRA_CSS = r"""
.wa-live-dot { display:inline-block; width:7px; height:7px; border-radius:50%; background:#25d366; margin-inline-start:6px; vertical-align:middle; }
.wa-live-link { display:inline-block; margin-top:4px; font-size:0.8em; word-break:break-all; color:#027eb5; }
.wa-live-summary { margin-top:4px; opacity:0.8; font-size:0.92em; }
.wa-app-subtitle.is-offline { color:#d9534f; }
.wa-msg--filtered { display:none; opacity:0.55; border:1px dashed #b0b8bd; }
body.show-filtered .wa-msg--filtered { display:block; }
.wa-live-tools { display:flex; gap:2px; align-items:center; }
.wa-live-btn { border:0; background:transparent; cursor:pointer; color:#54656f; border-radius:50%; width:38px; height:38px;
  display:inline-flex; align-items:center; justify-content:center; position:relative; font:inherit; text-decoration:none; }
.wa-live-btn:hover { background:#e2e5e8; }
.wa-live-btn.is-on { background:#d9fdd3; color:#008069; }
.wa-live-btn svg { width:22px; height:22px; fill:currentColor; }
.wa-live-count { position:absolute; top:0; inset-inline-end:-2px; background:#8696a0; color:#fff; font-size:10px; line-height:15px;
  min-width:15px; border-radius:8px; padding:0 3px; }
.wa-sidebar-header { padding-top: max(10px, env(safe-area-inset-top)); height: auto; min-height: 59px; }
.wa-chat-header { padding-top: max(10px, env(safe-area-inset-top)); }
#login { position:fixed; inset:0; background:#f0f2f5; display:flex; align-items:center; justify-content:center; z-index:100; padding:24px; }
#login[hidden] { display:none; }
.login-card { background:#fff; border-radius:16px; box-shadow:0 6px 24px rgba(11,20,26,.12); padding:32px 28px; width:100%; max-width:360px; text-align:center; }
.login-logo { width:72px; height:72px; border-radius:18px; margin:0 auto 12px; display:block; }
.login-card h1 { margin:0 0 4px; font-size:26px; color:#111b21; }
.login-card p { margin:0 0 20px; color:#667781; }
.login-card input[type=password] { width:100%; font-size:17px; padding:12px 14px; border:1px solid #d1d7db; border-radius:10px; outline:none; text-align:center; }
.login-card input[type=password]:focus { border-color:#00a884; }
.login-card label { display:flex; gap:8px; align-items:center; justify-content:center; margin:14px 0; color:#54656f; font-size:14px; }
.login-card button { width:100%; background:#00a884; color:#fff; border:0; border-radius:10px; padding:12px; font-size:17px; cursor:pointer; }
.login-card button:disabled { opacity:.6; }
#login-err { min-height:20px; margin-top:12px; color:#d9534f; font-size:14px; }
"""

INDEX_TEMPLATE = """<!doctype html>
<html lang="he" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="robots" content="noindex, nofollow">
<title>@@NAME@@</title>
<link rel="manifest" href="manifest.webmanifest">
<link rel="icon" href="icon-192.png">
<link rel="apple-touch-icon" href="apple-touch-icon.png">
<meta name="theme-color" content="#00a884">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="@@NAME@@">
<meta name="apple-mobile-web-app-status-bar-style" content="default">
<style>@@CSS@@</style>
<style>@@PAGECSS@@</style>
</head>
<body>
<div id="login" hidden>
  <form class="login-card" id="login-form" autocomplete="on">
    <img class="login-logo" src="icon-192.png" alt="">
    <h1>@@NAME@@</h1>
    <p>45 מניות במעקב</p>
    <input type="text" name="username" value="bahazana" autocomplete="username" hidden>
    <input type="password" id="login-pw" autocomplete="current-password" placeholder="סיסמה" required>
    <label><input type="checkbox" id="login-remember" checked> לזכור אותי במכשיר הזה</label>
    <button type="submit" id="login-btn">כניסה</button>
    <div id="login-err"></div>
  </form>
</div>
<main id="artifact-root"></main>
<script>function initWaUI() {@@UIJS@@}</script>
<script>@@APPJS@@</script>
</body>
</html>
"""


def make_icons(out: Path) -> None:
    from PIL import Image, ImageDraw

    def draw(size: int, pad_ratio: float = 0.0) -> Image.Image:
        s = size * 4
        im = Image.new("RGBA", (s, s), (0, 168, 132, 255))
        d = ImageDraw.Draw(im)
        pad = int(s * pad_ratio)
        c = s // 2
        # speech bubble
        r = int((s - 2 * pad) * 0.30)
        bx, by = c, int(c - (s - 2 * pad) * 0.02)
        d.ellipse([bx - r, by - r, bx + r, by + r], fill="white")
        d.polygon([(bx - int(r * .55), by + int(r * .70)), (bx - int(r * .95), by + int(r * 1.15)), (bx - int(r * .05), by + int(r * .95))], fill="white")
        # sound waves inside bubble
        g = (0, 168, 132, 255)
        w = max(4, int(r * 0.11))
        for k, rr in enumerate((0.22, 0.45, 0.68)):
            rad = int(r * rr)
            if k == 0:
                d.ellipse([bx - int(r * .35) - rad // 2, by - rad // 2, bx - int(r * .35) + rad // 2, by + rad // 2], fill=g)
            else:
                d.arc([bx - int(r * .35) - rad, by - rad, bx - int(r * .35) + rad, by + rad], -50, 50, fill=g, width=w)
        return im.resize((size, size), Image.LANCZOS)

    draw(192).save(out / "icon-192.png")
    draw(512).save(out / "icon-512.png")
    draw(512, 0.1).save(out / "icon-maskable-512.png")
    draw(180).convert("RGB").save(out / "apple-touch-icon.png")


def build(dashboard_html: Path, password: str, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    raw = dashboard_html.read_text(encoding="utf-8")
    parts = dashboard.extract_parts(raw)
    shell = dashboard.first_selected_fix(dashboard.clean_shell(parts["shell"]))

    crypto_path = out / "crypto.json"
    if crypto_path.exists():
        cj = json.loads(crypto_path.read_text())
    else:
        cj = {"salt": base64.b64encode(secrets.token_bytes(16)).decode(), "iter": PBKDF2_ITER, "v": 1}
        crypto_path.write_text(json.dumps(cj))
    key = derive_key(password, base64.b64decode(cj["salt"]), cj["iter"])
    (out / "app.enc").write_text(json.dumps(encrypt(key, shell)))

    page = INDEX_TEMPLATE
    for token, value in (("@@CSS@@", parts["css"]), ("@@PAGECSS@@", dashboard.PAGE_CSS + EXTRA_CSS),
                         ("@@UIJS@@", parts["ui_js"]), ("@@APPJS@@", APP_JS), ("@@NAME@@", dashboard.APP_NAME)):
        page = page.replace(token, value)
    (out / "index.html").write_text(page, encoding="utf-8")
    manifest = {
        "name": dashboard.APP_NAME, "short_name": dashboard.APP_NAME, "lang": "he", "dir": "rtl",
        "start_url": "./", "scope": "./", "display": "standalone",
        "background_color": "#f0f2f5", "theme_color": "#00a884",
        "icons": [
            {"src": "icon-192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "icon-512.png", "sizes": "512x512", "type": "image/png"},
            {"src": "icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
    }
    (out / "manifest.webmanifest").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
    (out / ".nojekyll").write_text("")
    make_icons(out)
    print(f"Site built in {out}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dashboard", type=Path, required=True)
    ap.add_argument("--out", type=Path, default=ROOT / "site")
    args = ap.parse_args()
    pw = os.environ.get("DESK_PASSWORD")
    if not pw:
        sys.exit("Set DESK_PASSWORD in the environment.")
    build(args.dashboard, pw, args.out)
