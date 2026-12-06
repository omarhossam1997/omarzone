#!/usr/bin/env python3
"""Daily price refresh for Noon Egypt (Jumia stays manual, Amazon prices are off).

Reads/writes the RAW data block inside index.html. Key comes from env SCRAPERAPI_KEY.

Fetching: three modes, picked by FETCH_MODE (playwright | scraperapi | direct). Default is
playwright when the module is installed, otherwise scraperapi when a key is set, otherwise direct.
Playwright drives a real headless Chromium, which is what gets past noon's Akamai bot protection.
Either way a failed fetch only skips that offer.

Amazon: AMAZON_PRICES is False on purpose. amazon.eg Associates policy (updated 14 Apr 2026)
allows Amazon prices only from Amazon-served links or the PA/Creators API, and bars price
tracking/alerting sites. While it is False this script never fetches an Amazon price and keeps
every amazon offer's price as null, so no scraped Amazon price can reach the page.

Safety rules: only updates offers that already exist; skips a store if the fetch fails or no
listing matches; rejects jumps over 25% (keeps old price, logs it); never invents prices."""
import os, re, sys, json, time, datetime, threading, urllib.parse, urllib.request, urllib.error
from concurrent.futures import ThreadPoolExecutor

KEY = os.environ.get("SCRAPERAPI_KEY", "")
HTML = os.path.join(os.path.dirname(__file__), "..", os.environ.get("TARGET", "index.html"))
MAX_JUMP = 0.25
AMAZON_PRICES = False   # keep False: no Amazon prices on this site unless Amazon clears it
BAD = ["remote","controller","case","cover","protector","charger","strap","refurb","renewed","used",
       "bundle","pack of","screen guard","accessor","skin","sleeve","holder","adapter","cable","filter",
       "replacement","spare","usa version","e-sim only","esim only","grade","bracket","mount"]
SUFFIX = ["pro","plus","max","ultra","fe","mini","lite"]
IGNORE = {"galaxy","5g","4g","wifi","ac","tv","uhd","4k","with","the"}

def words(t):
    t = t.lower()
    t = re.sub(r"(\d)\s*(gb|tb)", r"\1\2", t)
    return t, set(re.findall(r"[a-z0-9]+", t))

def tokens_for(q):
    _, w = words(q)
    return [x for x in re.findall(r"[a-z0-9]+", words(q)[0]) if x not in IGNORE]

def title_matches(q, title):
    tl, tw = words(title)
    if any(re.search(r"(?<![a-z])" + re.escape(b), tl) for b in BAD): return False
    qt = tokens_for(q); qset = set(qt)
    compact = re.sub(r"[^a-z0-9]", "", tl)
    for t in qt:
        codelike = len(t) >= 5 and re.search(r"\d", t) and re.search(r"[a-z]", t) and not re.fullmatch(r"\d+(gb|tb)", t)
        if codelike:
            sp = re.fullmatch(r"(\d{2,3})([a-z]\d{3,}\w*)", t)   # TV code like 50u8000h may be written "50 Inch ... U8000H"
            if t not in compact and not (sp and sp.group(1) in tw and sp.group(2) in compact): return False
        elif t not in tw: return False
    first4 = set(re.findall(r"[a-z0-9]+", " ".join(tl.split()[:4])))
    if qt[0] not in first4: return False           # brand/model must lead the title (rejects accessories)
    head = set(re.findall(r"[a-z0-9]+", " ".join(tl.split()[:8])))
    for s in SUFFIX:                       # "iphone 16" must not match "iphone 16 pro"
        if s in head and s not in qset: return False
    return True

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-EG,en;q=0.9,ar;q=0.8",
    "Cache-Control": "no-cache",
}

def _has_playwright():
    try:
        import playwright.sync_api  # noqa: F401
        return True
    except Exception:
        return False

# FETCH_MODE may be a list, tried in order: "scraperapi,playwright" means use the paid key while
# it works and drop to the free browser when it does not.
MODE_SPEC = os.environ.get("FETCH_MODE", "").strip().lower()
if MODE_SPEC:
    MODES = [m.strip() for m in MODE_SPEC.split(",") if m.strip()]
else:
    MODES = ["playwright"] if _has_playwright() else (["scraperapi"] if KEY else ["direct"])
MODE = ",".join(MODES)

_pw_lock = threading.Lock()
_pw = {}

def _pw_start(disable_http2=False):
    """Real Chromium, dressed like a person. Playwright leaves navigator.webdriver = true, which
    noon's Akamai bot manager reads, so we mask it and set a normal locale and timezone."""
    from playwright.sync_api import sync_playwright
    args = ["--no-sandbox", "--disable-dev-shm-usage", "--disable-blink-features=AutomationControlled"]
    if disable_http2:
        args.append("--disable-http2")     # workaround for ERR_HTTP2_PROTOCOL_ERROR resets
    _pw["pw"] = sync_playwright().start()
    _pw["browser"] = _pw["pw"].chromium.launch(args=args)
    _pw["ctx"] = _pw["browser"].new_context(
        user_agent=HEADERS["User-Agent"], locale="en-EG", timezone_id="Africa/Cairo",
        viewport={"width": 1366, "height": 900},
        extra_http_headers={"Accept-Language": "en-EG,en;q=0.9,ar;q=0.8"})
    _pw["ctx"].add_init_script(
        "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});")

def _pw_page_html(url):
    """Must be called from ONE thread only: the sync API is bound to the thread that started it.
    main() keeps playwright runs on a single-worker pool for exactly this reason."""
    with _pw_lock:
        if "browser" not in _pw:
            _pw_start()
        page = _pw["ctx"].new_page()
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            try:
                page.wait_for_selector('[data-qa="plp-product-box-name"]', timeout=20000)
            except Exception:
                pass                      # an empty search is a result too; the parser decides
            return page.content()
        finally:
            page.close()

def close_browser():
    if "browser" in _pw:
        try: _pw["browser"].close()
        except Exception: pass
        try: _pw["pw"].stop()
        except Exception: pass
        _pw.clear()

def _fetch_http(url, via_key):
    """Plain HTTP, either through ScraperAPI or straight at noon. On an HTTP error keep the
    response body: the body is what says whether a 403 is a plan limit, a bot challenge or a bad key."""
    if via_key:
        target = "https://api.scraperapi.com/?" + urllib.parse.urlencode({"api_key": KEY, "url": url})
        req = urllib.request.Request(target)
    else:
        req = urllib.request.Request(url, headers=HEADERS)
    err = "no attempt made"
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=100) as r:
                return r.read().decode("utf8", "ignore")
        except urllib.error.HTTPError as e:
            body = ""
            try: body = e.read().decode("utf8", "ignore")
            except Exception: pass
            body = " ".join(body.split())[:200]
            err = f"HTTP {e.code}: {body}" if body else f"HTTP {e.code}: {e.reason}"
            time.sleep(3)
        except Exception as e:
            err = str(e)
            time.sleep(3)
    raise RuntimeError(err)

def _fetch_playwright(url):
    last = None
    for attempt in range(3):
        try:
            return _pw_page_html(url)
        except Exception as e:
            last = e
            if attempt == 1:          # last resort: a fresh browser with HTTP/2 turned off
                close_browser()
                with _pw_lock:
                    try:
                        _pw_start(disable_http2=True)
                    except Exception as e2:
                        last = e2
            time.sleep(2)
    raise RuntimeError("playwright failed: " + str(last)[:200])

def fetch(url, html_out=True):
    """Try each mode in MODES until one returns a page. A mode that raises just hands over to
    the next one, so a dead ScraperAPI key falls through to the browser instead of failing the run."""
    last = None
    for m in MODES:
        try:
            if m == "playwright":
                return _fetch_playwright(url)
            if m == "scraperapi":
                if not KEY:
                    last = RuntimeError("scraperapi: SCRAPERAPI_KEY is not set")
                    continue
                return _fetch_http(url, True)
            return _fetch_http(url, False)
        except Exception as e:
            last = e
    raise RuntimeError("all fetch modes failed: " + str(last)[:200])

def parse_noon(h):
    out = []
    for m in re.finditer(r'data-qa="plp-product-box-name"[^>]*title="([^"]+)"', h):
        seg = h[m.end(): m.end() + 6000]
        nxt = seg.find('plp-product-box-name')
        if nxt > 0: seg = seg[:nxt]
        pm = re.search(r'class="_amount_[^"]*">([\d,]+)<', seg)
        prev = [x for x in re.finditer(r'href="(/egypt-en/[^"?]*/p/)[^"]*"', h[:m.start()])]
        path = prev[-1].group(1) if prev else ""
        if pm: out.append((m.group(1), float(pm.group(1).replace(",", "")), path))
    return out

def parse_amazon(h):
    out = []
    for b in re.split(r'(?=<div[^>]+data-component-type="s-search-result")', h)[1:]:
        t = re.search(r"<h2[^>]*>(.*?)</h2>", b, re.S)
        al = re.search(r'<img[^>]+alt="([^"]+)"', b)
        title = re.sub(r"<[^>]+>", " ", t.group(1)) if t else ""
        if al and len(al.group(1)) > len(title): title = al.group(1)
        p = re.search(r'a-offscreen">\s*EGP\s*([\d,]+(?:\.\d+)?)', b)
        a = re.search(r'data-asin="(\w{10})"', b)
        if title.strip() and p: out.append((re.sub(r"\s+", " ", title).strip(), float(p.group(1).replace(",", "")), a.group(1) if a else ""))
    return out

STORES = {"noon": ("https://www.noon.com/egypt-en/search/?q=", parse_noon)}
if AMAZON_PRICES:
    STORES["amazon"] = ("https://www.amazon.eg/s?k=", parse_amazon)

def job(args):
    p, st = args
    base, parser = STORES[st]
    url = base + urllib.parse.quote(p["q"] if st == "noon" else p["q"].replace(" ", "+"), safe="+")
    try:
        items = parser(fetch(url))
    except Exception as e:
        return p["id"], st, "fetch_failed: " + str(e)[:80], None
    if not items: return p["id"], st, "no_results_parsed", None
    ok = [it for it in items if title_matches(p["q"], it[0])]
    if not ok: return p["id"], st, "no_matching_listing", None
    best = min(ok, key=lambda x: x[1])
    if st == "amazon" and len(best) > 2 and best[2]:
        # the search card shows the lowest offer; the product page (what the buyer lands on) can be higher, so use the page price
        err = "product_page_price_not_found"
        for attempt in range(3):          # the page sometimes comes back without the price block
            try:
                ph = fetch("https://www.amazon.eg/dp/" + best[2])
            except Exception as e:
                err = "product_page_fetch_failed: " + str(e)[:60]; continue
            m = (re.search(r'corePriceDisplay_desktop_feature_div.{0,12000}?a-offscreen">\s*EGP\s*([\d,\.]+)', ph, re.S)
                 or re.search(r'priceToPay.{0,1500}?a-offscreen">\s*EGP\s*([\d,\.]+)', ph, re.S)
                 or re.search(r'id="apex_desktop".{0,12000}?a-offscreen">\s*EGP\s*([\d,\.]+)', ph, re.S)
                 or re.search(r'a-offscreen">\s*EGP\s*([\d,\.]+)', ph))
            if m:
                best = (best[0], float(m.group(1).replace(",", "")), best[2]); err = ""; break
        if err: return p["id"], st, err, None
    return p["id"], st, "ok", best

def ar_digits(s): return s.translate(str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩"))
MONTHS = ["يناير","فبراير","مارس","أبريل","مايو","يونيو","يوليو","أغسطس","سبتمبر","أكتوبر","نوفمبر","ديسمبر"]

def main():
    mode = MODE
    print(f"mode={MODE}")
    s = open(HTML, encoding="utf8").read()
    m = re.search(r"/\*DATA_START\*/\s*var RAW=(\[.*?\]);\s*/\*DATA_END\*/", s, re.S)
    raw = json.loads(m.group(1))
    today = datetime.date.today()
    byid = {p["id"]: p for p in raw}
    log, updated = [], 0

    # Amazon stays a link-only slot: no price is ever written while AMAZON_PRICES is False.
    if not AMAZON_PRICES:
        for p in raw:
            a = p["offers"].get("amazon")
            if a and a[0] is not None:
                p["offers"]["amazon"] = [None] + list(a[1:])
                log.append(f"AMAZON {p['id']}: price cleared (policy: no Amazon prices on this site)")

    # Jumia is not fetched automatically: prices, product links and affiliate short links come from jumia.json (edited by hand)
    jpath = os.path.join(os.path.dirname(HTML), "jumia.json")
    if os.path.exists(jpath):
        for pid, j in json.load(open(jpath, encoding="utf8")).items():
            if pid in byid and "jumia" in byid[pid]["offers"]:
                note = byid[pid]["offers"]["jumia"][1]
                byid[pid]["offers"]["jumia"] = [j["price"], note, j.get("date", ""), j.get("link", ""), j.get("url", "")]
                log.append(f"JUMIA {pid}: {j['price']} {'affiliate link' if j.get('link') else 'no affiliate link yet'}")
    if os.environ.get("SKIP_FETCH"): tasks, results = [], []
    else:
        tasks = [(p, st) for p in raw for st in STORES if st in p["offers"] and (not os.environ.get("ONLY") or p["id"] in os.environ["ONLY"].split(","))]
        workers = 1 if "playwright" in MODES else 4   # sync Playwright must stay on one thread
        with ThreadPoolExecutor(workers) as ex: results = list(ex.map(job, tasks))
    for pid, st, status, hit in results:
        p = byid[pid]; old = p["offers"][st][0]
        if status != "ok": log.append(f"SKIP {pid}/{st}: {status} (kept {old:g})"); continue
        title, price = hit[0], hit[1]; asin = hit[2] if len(hit) > 2 else ""
        if abs(price - old) / old > MAX_JUMP:
            log.append(f"HOLD {pid}/{st}: {old:g} -> {price:g} jump over 25%, kept old, check by hand [{title[:60]}]"); continue
        p["offers"][st] = [round(price), p["offers"][st][1], today.isoformat()] + ([asin] if asin else [])
        if price != old: log.append(f"CHANGE {pid}/{st}: {old:g} -> {price:g}")
        updated += 1
    # Only touch the page when at least one offer was really refreshed. A day where every fetch
    # fails must not move ASOF forward: the date on the site is a claim about the prices.
    if updated:
        block = "/*DATA_START*/ var RAW=" + json.dumps(raw, ensure_ascii=False, separators=(",", ":")) + "; /*DATA_END*/"
        s = s[:m.start()] + block + s[m.end():]
        asof = ar_digits(f"{today.day} {MONTHS[today.month-1]} {today.year}")
        s = re.sub(r'var ASOF="[^"]*"', f'var ASOF="{asof}"', s, 1)
        open(HTML, "w", encoding="utf8").write(s)
    summary = f"{today} updated {updated}/{len(tasks)} offers [{mode}]\n" + "\n".join(log)
    open(os.path.join(os.path.dirname(HTML), "last-run.txt"), "w", encoding="utf8").write(summary + "\n")
    print(summary)
    close_browser()
    if updated == 0 and tasks: sys.exit(1)   # makes the GitHub run show red when everything failed

if __name__ == "__main__": main()
