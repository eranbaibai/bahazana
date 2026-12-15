"""Turns an exported AlphaSense WhatsApp dashboard into the clean "בהאזנה" content:
only the WhatsApp UI, no branding, no citation chips, and no paid broker research."""

import html as htmllib
import re

APP_NAME = "בהאזנה"

# Messages whose text centres on a named bank/broker's research are removed.
BROKER_NAMES = [
    "Bernstein", "Jefferies", "Cowen", "Evercore", "Wolfe", "Cantor", "Piper", "Morgan Stanley",
    "Goldman", "UBS", "Barclays", "BofA", "Bank of America", "Citi ", "Citigroup", "KeyBanc",
    "Raymond James", "Mizuho", "RBC", "Deutsche Bank", "Wedbush", "Needham", "Oppenheimer",
    "HSBC", "Macquarie", "BMO", "Truist", "Stifel", "Bernstein", "Redburn", "Baird", "Wells Fargo Securities",
]


def _balanced(s: str, start_marker: str, tag: str) -> str:
    start = s.find(start_marker)
    if start == -1:
        raise ValueError(f"marker not found: {start_marker}")
    depth = 0
    for m in re.compile(rf"<(/?){tag}\b", re.I).finditer(s, start):
        depth += -1 if m.group(1) else 1
        if depth == 0:
            return s[start: s.find(">", m.end()) + 1]
    raise ValueError("unbalanced tags")


def extract_parts(raw: str) -> dict:
    """Returns {'css', 'shell', 'ui_js'} from an exported dashboard (raw or already cleaned)."""
    styles = re.findall(r"<style[^>]*>(.*?)</style>", raw, re.S | re.I)
    css = next((s for s in styles if ".wa-shell" in s and "@font-face" not in s), "")
    css = "\n".join(l for l in css.splitlines() if "--omg-" not in l)
    shell = _balanced(raw, '<section class="wa-shell"', "section")
    scripts = re.findall(r"<script>(.*?)</script>", raw, re.S)
    ui_js = next((s for s in scripts if 'getElementById("wa-shell")' in s), "")
    return {"css": css, "shell": shell, "ui_js": ui_js}


def _text(fragment: str) -> str:
    return " ".join(htmllib.unescape(re.sub(r"<[^>]+>", " ", fragment)).split())


def clean_shell(shell: str) -> str:
    # 1. citation chips
    shell = re.sub(r'<span class="cite-following">\s*<sup class="cite-ref">.*?</sup>\s*</span>', "", shell, flags=re.S)
    shell = re.sub(r'<sup class="cite-ref">.*?</sup>', "", shell, flags=re.S)
    shell = re.sub(r"(&nbsp;|\s)+(</p>)", r"\2", shell)

    # 2. broker research: broker-sender messages, analyst "bottom line" messages, and any message built on a named broker
    def drop_article(m: re.Match) -> str:
        cls, body = m.group(1), m.group(2)
        if "wa-msg--out" in cls or "wa-msg-sender--broker" in body:
            return ""
        txt = _text(body)
        if any(b in txt for b in BROKER_NAMES):
            return ""
        return m.group(0)

    shell = re.sub(r'<article class="(wa-msg[^"]*)">(.*?)</article>', drop_article, shell, flags=re.S)

    # 3. date chips left with no message after them
    shell = re.sub(
        r'\s*<div class="wa-date-chip">[^<]*</div>(?=\s*(<div class="wa-date-chip">|</div>\s*(<!--|</div>)))',
        "", shell,
    )

    # 4. per-thread: rebuild contact preview / status from what is left
    threads = {}
    for m in re.finditer(r'<div class="wa-thread" data-thread="([A-Z.]+)"[^>]*>(.*?)\n            </div>', shell, re.S):
        arts = re.findall(r'<p class="wa-msg-text">(.*?)</p>', m.group(2), re.S)
        threads[m.group(1)] = arts

    def fix_contact(m: re.Match) -> str:
        block = m.group(0)
        ticker = re.search(r'data-ticker="([^"]+)"', block).group(1)
        arts = threads.get(ticker, [])
        preview = _text(arts[-1])[:90] if arts else "אין עדכונים עדיין · ממתין לידיעה הבאה"
        status = f"{len(arts)} עדכונים בארכיון" if arts else "ממתין לעדכונים"
        block = re.sub(r'data-status="[^"]*"', f'data-status="{htmllib.escape(status)}"', block)
        block = re.sub(r'data-cat="[^"]*"', lambda c: 'data-cat="' + " ".join(
            x for x in c.group(0)[10:-1].split() if x != "brokers") + '"', block)
        block = re.sub(r'(<span class="wa-contact-preview">).*?(</span>)',
                       lambda p: p.group(1) + htmllib.escape(preview) + p.group(2), block, flags=re.S)
        block = re.sub(r'\s*<span class="wa-unread-badge">\d+</span>', "", block)
        block = block.replace(" has-unread", "")
        return block

    shell = re.sub(r'<li class="wa-contact-item.*?</li>', fix_contact, shell, flags=re.S)

    # empty threads get a friendly placeholder
    def fill_empty(m: re.Match) -> str:
        if "<article" in m.group(2):
            return m.group(0)
        return (m.group(1) + '\n              <div class="wa-encryption-chip">אין עדכונים עדיין. '
                'ידיעות חדשות יופיעו כאן אחרי סינון AI.</div>' + m.group(3))

    shell = re.sub(r'(<div class="wa-thread" data-thread="[A-Z.]+"[^>]*>)(.*?)(\n            </div>)', fill_empty, shell, flags=re.S)

    # 5. chrome: name, filters, info chips, composer
    shell = re.sub(r'<button type="button" class="wa-pill" data-filter="brokers">.*?</button>\s*', "", shell, flags=re.S)
    shell = re.sub(r'(<h1 class="wa-app-title">).*?(</h1>)', rf"\g<1>{APP_NAME}\g<2>", shell, flags=re.S)
    shell = re.sub(r'(<div class="wa-user-avatar"[^>]*>).*?(</div>)', r"\g<1>ב\g<2>", shell, flags=re.S)
    shell = re.sub(r'(<p class="wa-app-subtitle">).*?(</p>)', r"\g<1>45 מניות במעקב\g<2>", shell, flags=re.S)
    shell = shell.replace('aria-label="דסק מעקב מניות בסגנון וואטסאפ"', f'aria-label="{APP_NAME}"')
    shell = re.sub(
        r'<div class="wa-encryption-chip">כל הודעה.*?</div>',
        '<div class="wa-encryption-chip">עדכונים חדשים נכנסים לתחתית השיחה, אחרי סינון AI.</div>', shell, flags=re.S)
    shell = re.sub(r'<div class="wa-composer-box">.*?</div>',
                   '<div class="wa-composer-box" id="wa-composer-text">השיחה מתעדכנת אוטומטית</div>', shell, flags=re.S)
    return shell


def first_selected_fix(shell: str) -> str:
    """Make sure the header shows the first contact's details (the original header pointed at a fixed company)."""
    m = re.search(r'<li class="wa-contact-item[^"]*"[^>]*data-ticker="([^"]+)"[^>]*data-name="([^"]+)"[^>]*data-status="([^"]*)"', shell, re.S)
    if m:
        shell = re.sub(r'(<p class="wa-chat-peer-status" id="wa-active-status">).*?(</p>)',
                       lambda p: p.group(1) + m.group(3) + p.group(2), shell, flags=re.S)
    return shell


PAGE_CSS = """
html, body { height: 100%; }
body { background: #f0f2f5; }
#artifact-root { padding: 0 !important; max-width: none !important; min-height: 100vh; min-height: 100dvh; }
.wa-shell { height: 100vh !important; height: 100dvh !important; max-height: none !important; min-height: 0 !important;
            border: 0 !important; border-radius: 0 !important; box-shadow: none !important; }
"""


def build_clean_page(raw: str) -> str:
    """Full clean standalone page (used by the local desktop version)."""
    p = extract_parts(raw)
    shell = first_selected_fix(clean_shell(p["shell"]))
    return (
        "<!doctype html>\n<html lang=\"he\" dir=\"rtl\">\n<head>\n<meta charset=\"utf-8\">\n"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1, viewport-fit=cover\">\n"
        f"<title>{APP_NAME}</title>\n<style>{p['css']}</style>\n<style id=\"wa-overrides\">{PAGE_CSS}</style>\n"
        "</head>\n<body>\n<main id=\"artifact-root\">\n"
        f"{shell}\n</main>\n<script>{p['ui_js']}</script>\n</body>\n</html>\n"
    )
