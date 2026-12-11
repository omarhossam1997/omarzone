#!/usr/bin/env python3
"""Update omarzone prices (Noon + Jumia) and refresh index.html.

Run by .github/workflows/refresh.yml (twice daily, 05:17 and 17:17 UTC) or
by hand:
    SCRAPERAPI_KEY=... FETCH_MODE=scraperapi,playwright python3 scripts/update_prices.py

Contract (kept from the previous script):
- Reads product data (RAW) from index.html between /*DATA_START*/ and
  /*DATA_END*/, and Jumia data from jumia.json.
- Fetches current Noon prices (ScraperAPI first, Playwright/Chromium
  fallback) and current Jumia prices. Amazon prices are fetched too
  (ScraperAPI only, never Playwright/direct) and shown on the site, by
  Omar's explicit decision (2026-12-11): he accepts the Associates
  policy risk himself.
- Noon is Egypt-off: noon offers for country "eg" are skipped entirely.
- Writes updated prices/dates back into index.html (RAW + REFRESHED +
  ASOF/ASOF_EN) and jumia.json, and writes last-run.txt in the established
  format (JUMIA lines, CHANGE/SKIP lines for Noon).
- Records one daily snapshot per successfully fetched jumia/noon/amazon
  price into history.json (at most one per day per product/store, newest
  HIST_MAX kept).
- One bad product never fails the whole run: failures are logged as SKIP
  lines and old prices are kept.
"""
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
    CAIRO = ZoneInfo("Africa/Cairo")
except Exception:  # pragma: no cover - very old Python
    CAIRO = timezone(timedelta(hours=2))

ROOT = Path(__file__).resolve().parent.parent
INDEX = ROOT / "index.html"
JUMIA_JSON = ROOT / "jumia.json"
LAST_RUN = ROOT / "last-run.txt"
HISTORY_JSON = ROOT / "history.json"
HIST_MAX = 120  # keep at most this many daily snapshots per product/store

AR_MONTHS = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو",
             "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"]
AR_DIGITS = "٠١٢٣٤٥٦٧٨٩"
EN_MONTHS = ["January", "February", "March", "April", "May", "June",
             "July", "August", "September", "October", "November", "December"]
SEARCH = {"eg": "/egypt-en/search/?q=",
          "sa": "/saudi-en/search/?q=",
          "ae": "/uae-en/search/?q="}

USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")


def today_cairo():
    return datetime.now(CAIRO).date()


def ar_num(n):
    return "".join(AR_DIGITS[int(ch)] if ch.isdigit() else ch for ch in str(n))


def ar_date(d):
    return f"{ar_num(d.day)} {AR_MONTHS[d.month - 1]} {ar_num(d.year)}"


def en_date(d):
    return f"{d.day} {EN_MONTHS[d.month - 1]} {d.year}"


def to_num(v):
    try:
        if isinstance(v, bool):
            return None
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def sane(price, old):
    """Reject nonsense extractions (0, negative, or wildly off the old price)."""
    if price is None or price <= 0:
        return False
    if old:
        if price < old * 0.3 or price > old * 3:
            return False
    return True


# ---------------- fetching ----------------

def fetch_scraperapi(url, key):
    api = ("http://api.scraperapi.com/?api_key=" + urllib.parse.quote(key)
           + "&url=" + urllib.parse.quote(url, safe=""))
    req = urllib.request.Request(api, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=90) as r:
        return r.read().decode("utf-8", "ignore")


def fetch_playwright(url):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page(user_agent=USER_AGENT)
            page.goto(url, wait_until="domcontentloaded", timeout=90000)
            page.wait_for_timeout(4000)
            return page.content()
        finally:
            browser.close()


def fetch_html(url, modes):
    for mode in modes:
        try:
            if mode == "scraperapi":
                key = os.environ.get("SCRAPERAPI_KEY", "")
                if not key:
                    continue
                return fetch_scraperapi(url, key)
            if mode == "playwright":
                return fetch_playwright(url)
        except Exception:
            continue
    return None


# ---------------- price extraction ----------------

def find_price_in_jsonld(data):
    if isinstance(data, dict):
        graph = data.get("@graph")
        if isinstance(graph, list):
            for item in graph:
                p = find_price_in_jsonld(item)
                if p is not None:
                    return p
        offers = data.get("offers")
        if isinstance(offers, dict) and "price" in offers:
            return to_num(offers["price"])
        if isinstance(offers, list):
            for offer in offers:
                if isinstance(offer, dict) and "price" in offer:
                    return to_num(offer["price"])
        if "price" in data:
            return to_num(data["price"])
    elif isinstance(data, list):
        for item in data:
            p = find_price_in_jsonld(item)
            if p is not None:
                return p
    return None


def extract_price(html, old):
    """Best-effort current price from a store product page."""
    for m in re.finditer(
            r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>',
            html, re.S | re.I):
        try:
            data = json.loads(m.group(1))
        except Exception:
            continue
        price = find_price_in_jsonld(data)
        if sane(price, old):
            return price
    for pat in (r'"price"\s*:\s*"?([\d,]+(?:\.\d+)?)"?',
                r'price[^0-9]{0,40}?([\d,]+(?:\.\d+)?)'):
        m = re.search(pat, html)
        if m:
            price = to_num(m.group(1))
            if sane(price, old):
                return price
    return None


# ---------------- Amazon ----------------

AMAZON_BLOCK_MARKERS = (
    "عذرًا", "عذراً",  # Amazon.eg Arabic block page ("عذرًا!")
    "Enter the characters you see below",  # captcha page
    "automated access to Amazon data",  # block page footer
)

AR_TO_EN_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")


def is_amazon_blocked(html):
    return any(m in html for m in AMAZON_BLOCK_MARKERS)


def extract_amazon_price(html, old):
    """Current price from an amazon.eg product page (ScraperAPI HTML).

    Returns None for block/captcha pages, pages without a price, or
    implausible extractions. Tries, in order: JSON-LD offers.price,
    Amazon's own priceToPay/displayPrice JSON, the a-price whole/fraction
    markup, then the priceblock spans.
    """
    if not html:
        return None
    if is_amazon_blocked(html):
        return None
    text = html.translate(AR_TO_EN_DIGITS)
    for m in re.finditer(
            r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>',
            text, re.S | re.I):
        try:
            data = json.loads(m.group(1))
        except Exception:
            continue
        price = find_price_in_jsonld(data)
        if sane(price, old):
            return price
    for pat in (r'"priceToPay"\s*:\s*\{\s*"amount"\s*:\s*([\d,]+(?:\.\d+)?)',
                r'"displayPrice"\s*:\s*"[^"]*?([\d,]+(?:\.\d+)?)',
                r'"corePriceDisplay"\s*:\s*"[^"]*?([\d,]+(?:\.\d+)?)'):
        m = re.search(pat, text)
        if m:
            price = to_num(m.group(1))
            if sane(price, old):
                return price
    m = re.search(r'class="a-price-whole">([\d,]+)<', text)
    if m:
        whole = to_num(m.group(1))
        frac = re.search(r'class="a-price-fraction">(\d{1,2})<', text)
        price = None
        if whole is not None:
            price = whole + (float("0." + frac.group(1)) if frac else 0.0)
        if sane(price, old):
            return price
    m = re.search(r'id="priceblock_(?:ourprice|dealprice|saleprice)"[^>]*>', text)
    if m:
        chunk = re.sub(r'<[^>]+>', ' ', text[m.end():m.end() + 200])
        m2 = re.search(r'([\d,]+(?:\.\d+)?)', chunk)
        if m2:
            price = to_num(m2.group(1))
            if sane(price, old):
                return price
    return None


# ---------------- data ----------------

def load_index():
    text = INDEX.read_text(encoding="utf-8")
    m = re.search(
        r"/\*DATA_START\*/\s*var RAW=(.*?);\s*var REFRESHED=\"([^\"]*)\";\s*/\*DATA_END\*/",
        text, re.S)
    if not m:
        raise SystemExit("DATA block not found in index.html")
    return text, json.loads(m.group(1))


def save_index(text, raw, refreshed_iso, d):
    new_block = ("/*DATA_START*/ var RAW="
                 + json.dumps(raw, ensure_ascii=False, separators=(",", ":"))
                 + "; var REFRESHED=\"" + refreshed_iso + "\"; /*DATA_END*/")
    new_text, n = re.subn(r"/\*DATA_START\*/.*?/\*DATA_END\*/",
                          lambda _: new_block, text, count=1, flags=re.S)
    if n != 1:
        raise SystemExit("failed to replace DATA block in index.html")
    new_text, n = re.subn(r'var ASOF="[^"]*";',
                          'var ASOF="' + ar_date(d) + '";', new_text, count=1)
    if n == 1:
        new_text, _ = re.subn(r'var ASOF_EN="[^"]*";',
                              'var ASOF_EN="' + en_date(d) + '";', new_text, count=1)
    INDEX.write_text(new_text, encoding="utf-8")


def load_history():
    """Price-history snapshots: {pid: {store: [[date, price], ...]}}.

    Stores recorded: jumia, noon and amazon (Amazon added 2026-12-11 by
    Omar's decision). A missing or corrupt file starts empty so a
    bad history file can never fail a price run.
    """
    try:
        data = json.loads(HISTORY_JSON.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    clean = {}
    for pid, stores in data.items():
        if not isinstance(stores, dict):
            continue
        entry = {}
        for store, pts in stores.items():
            if store not in ("jumia", "noon", "amazon") or not isinstance(pts, list):
                continue
            good = [p for p in pts
                    if isinstance(p, list) and len(p) == 2
                    and isinstance(p[0], str) and isinstance(p[1], (int, float))]
            if good:
                entry[store] = good[-HIST_MAX:]
        if entry:
            clean[pid] = entry
    return clean


def record_history(history, pid, store, today, price):
    """Append one [today, price] snapshot if the last one is older.

    At most one snapshot per day per product/store; keeps the newest
    HIST_MAX entries. Returns True when a snapshot was added.
    """
    if store not in ("jumia", "noon", "amazon"):
        return False
    if not isinstance(price, (int, float)):
        return False
    price = int(price) if float(price).is_integer() else price
    per_store = history.setdefault(pid, {})
    pts = per_store.setdefault(store, [])
    if pts and pts[-1][0] == today:
        return False
    pts.append([today, price])
    del pts[:-HIST_MAX]
    return True


def noon_url(p, offer):
    path = offer[3] if len(offer) > 3 else ""
    c = p.get("c", "eg")
    if path:
        if path.startswith("http"):
            return path
        return "https://www.noon.com" + path
    q = p.get("q") or p.get("name", "")
    return "https://www.noon.com" + SEARCH.get(c, SEARCH["eg"]) + urllib.parse.quote(q)


def main():
    modes = [m.strip() for m in os.environ.get("FETCH_MODE", "scraperapi,playwright").split(",") if m.strip()]
    text, raw = load_index()
    jumia = json.loads(JUMIA_JSON.read_text(encoding="utf-8"))
    history = load_history()
    history_changed = False
    d = today_cairo()
    today = d.isoformat()
    refreshed = datetime.now(CAIRO).isoformat(timespec="seconds")

    jumia_lines = []
    noon_lines = []
    amazon_lines = []
    noon_total = 0
    noon_ok = 0
    amazon_total = 0
    amazon_ok = 0
    jumia_changed = False

    for p in raw:
        pid = p["id"]
        country = p.get("c", "eg")
        offers = p.get("offers", {})

        # ---- Jumia ----
        if "jumia" in offers:
            jo = offers["jumia"]
            jdata = jumia.get(pid, {})
            url = jdata.get("url") or (jo[4] if len(jo) > 4 else "")
            old = jo[0] if isinstance(jo[0], (int, float)) else jdata.get("price")
            price = None
            if url:
                html = fetch_html(url, modes)
                if html:
                    price = extract_price(html, old)
            if price is not None and price != old:
                jo[0] = int(price) if float(price).is_integer() else price
                jo[2] = today
                if pid in jumia:
                    jumia[pid]["price"] = jo[0]
                    jumia[pid]["date"] = today
                    jumia_changed = True
            if price is not None:
                history_changed = record_history(history, pid, "jumia", today, price) or history_changed
            shown = jo[0] if isinstance(jo[0], (int, float)) else (jdata.get("price") or "")
            link = jo[3] if len(jo) > 3 else ""
            jumia_lines.append(
                f"JUMIA {pid}: {shown} {'affiliate link' if link else 'no affiliate link yet'}")

        # ---- Amazon (Egypt only; ScraperAPI only — never direct/Playwright) ----
        # Omar's explicit decision (2026-12-11): show Amazon prices and
        # accept the Associates-policy risk himself.
        if "amazon" in offers and country == "eg":
            ao = offers["amazon"]
            asin = ao[3] if len(ao) > 3 else ""
            old = ao[0] if isinstance(ao[0], (int, float)) else None
            price = None
            reason = None
            if not asin:
                reason = "no_asin"
            else:
                amazon_total += 1
                key = os.environ.get("SCRAPERAPI_KEY", "")
                html = None
                if not key:
                    reason = "no_scraperapi_key"
                else:
                    try:
                        html = fetch_scraperapi(
                            "https://www.amazon.eg/dp/" + asin, key)
                    except Exception:
                        html = None
                    if html is None:
                        reason = "fetch_failed"
                    elif is_amazon_blocked(html):
                        reason = "blocked"
                    else:
                        price = extract_amazon_price(html, old)
                        if price is None:
                            reason = "no_price"
            if price is None:
                amazon_lines.append(f"SKIP {pid}/amazon: {reason} (kept {old})")
            else:
                amazon_ok += 1
                history_changed = record_history(history, pid, "amazon", today, price) or history_changed
                if old is None or price != old:
                    ao[0] = int(price) if float(price).is_integer() else price
                    ao[1] = ""
                    ao[2] = today
                amazon_lines.append(f"AMAZON {pid}: {ao[0]}")

        # ---- Noon (Egypt is off by design) ----
        if "noon" in offers:
            if country == "eg":
                continue
            no = offers["noon"]
            old = no[0] if isinstance(no[0], (int, float)) else None
            noon_total += 1
            url = noon_url(p, no)
            price = None
            html = fetch_html(url, modes)
            if html:
                price = extract_price(html, old)
            if price is None:
                reason = "no_matching_listing" if not (len(no) > 3 and no[3]) else "fetch_failed"
                noon_lines.append(f"SKIP {pid}/noon: {reason} (kept {old})")
                continue
            noon_ok += 1
            history_changed = record_history(history, pid, "noon", today, price) or history_changed
            if old is None or price != old:
                no[0] = int(price) if float(price).is_integer() else price
                no[2] = today
                if old is not None:
                    noon_lines.append(f"CHANGE {pid}/noon: {old} -> {no[0]}")

    if history_changed:
        HISTORY_JSON.write_text(json.dumps(history, ensure_ascii=False, indent=1) + "\n",
                                encoding="utf-8")
    save_index(text, raw, refreshed, d)
    if jumia_changed:
        JUMIA_JSON.write_text(json.dumps(jumia, ensure_ascii=False, indent=1) + "\n",
                              encoding="utf-8")
    lines = [f"{today} updated {noon_ok}/{noon_total} offers [{','.join(modes)}]"]
    lines.extend(jumia_lines)
    lines.extend(amazon_lines)
    lines.extend(noon_lines)
    LAST_RUN.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"done: noon {noon_ok}/{noon_total} updated, "
          f"amazon {amazon_ok}/{amazon_total} updated, "
          f"{len(noon_lines)} noon log lines, {len(jumia_lines)} jumia lines, "
          f"{len(amazon_lines)} amazon lines")


if __name__ == "__main__":
    main()
