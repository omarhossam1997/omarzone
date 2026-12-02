#!/usr/bin/env python3
"""Daily price refresh for Noon and Amazon.eg (Jumia stays manual).
Reads/writes the RAW data block inside index.html. Key comes from env SCRAPERAPI_KEY.
Safety rules: only updates offers that already exist; skips a store if the fetch fails or no
listing matches; rejects jumps over 20% (keeps old price, logs it); never invents prices."""
import os, re, sys, json, time, datetime, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

KEY = os.environ.get("SCRAPERAPI_KEY", "")
HTML = os.path.join(os.path.dirname(__file__), "..", os.environ.get("TARGET", "index.html"))
MAX_JUMP = 0.20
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

def fetch(url, html_out=True):
    api = "https://api.scraperapi.com/?" + urllib.parse.urlencode({"api_key": KEY, "url": url})
    for attempt in range(2):
        try:
            with urllib.request.urlopen(api, timeout=100) as r:
                return r.read().decode("utf8", "ignore")
        except Exception as e:
            err = str(e)
            time.sleep(3)
    raise RuntimeError(err)

def parse_noon(h):
    out = []
    for m in re.finditer(r'data-qa="plp-product-box-name"[^>]*title="([^"]+)"', h):
        seg = h[m.end(): m.end() + 6000]
        nxt = seg.find('plp-product-box-name')
        if nxt > 0: seg = seg[:nxt]
        pm = re.search(r'class="_amount_[^"]*">([\d,]+)<', seg)
        if pm: out.append((m.group(1), float(pm.group(1).replace(",", ""))))
    return out

def parse_amazon(h):
    out = []
    for b in re.split(r'(?=<div[^>]+data-component-type="s-search-result")', h)[1:]:
        t = re.search(r"<h2[^>]*>(.*?)</h2>", b, re.S)
        al = re.search(r'<img[^>]+alt="([^"]+)"', b)
        title = re.sub(r"<[^>]+>", " ", t.group(1)) if t else ""
        if al and len(al.group(1)) > len(title): title = al.group(1)
        p = re.search(r'a-offscreen">\s*EGP\s*([\d,]+(?:\.\d+)?)', b)
        if title.strip() and p: out.append((re.sub(r"\s+", " ", title).strip(), float(p.group(1).replace(",", ""))))
    return out

STORES = {
  "noon": ("https://www.noon.com/egypt-en/search/?q=", parse_noon),
  "amazon": ("https://www.amazon.eg/s?k=", parse_amazon),
}

def job(args):
    p, st = args
    base, parser = STORES[st]
    url = base + urllib.parse.quote(p["q"] if st == "noon" else p["q"].replace(" ", "+"), safe="+")
    try:
        items = parser(fetch(url))
    except Exception as e:
        return p["id"], st, "fetch_failed: " + str(e)[:80], None
    if not items: return p["id"], st, "no_results_parsed", None
    ok = [(t, pr) for t, pr in items if title_matches(p["q"], t)]
    if not ok: return p["id"], st, "no_matching_listing", None
    return p["id"], st, "ok", min(ok, key=lambda x: x[1])

def ar_digits(s): return s.translate(str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩"))
MONTHS = ["يناير","فبراير","مارس","أبريل","مايو","يونيو","يوليو","أغسطس","سبتمبر","أكتوبر","نوفمبر","ديسمبر"]

def main():
    if not KEY: sys.exit("SCRAPERAPI_KEY missing")
    s = open(HTML, encoding="utf8").read()
    m = re.search(r"/\*DATA_START\*/\s*var RAW=(\[.*?\]);\s*/\*DATA_END\*/", s, re.S)
    raw = json.loads(m.group(1))
    today = datetime.date.today()
    tasks = [(p, st) for p in raw for st in STORES if st in p["offers"]]
    with ThreadPoolExecutor(4) as ex: results = list(ex.map(job, tasks))
    byid = {p["id"]: p for p in raw}
    log, updated = [], 0
    for pid, st, status, hit in results:
        p = byid[pid]; old = p["offers"][st][0]
        if status != "ok": log.append(f"SKIP {pid}/{st}: {status} (kept {old:g})"); continue
        title, price = hit
        if abs(price - old) / old > MAX_JUMP:
            log.append(f"HOLD {pid}/{st}: {old:g} -> {price:g} jump over 20%, kept old, check by hand [{title[:60]}]"); continue
        p["offers"][st] = [round(price), p["offers"][st][1], today.isoformat()]
        if price != old: log.append(f"CHANGE {pid}/{st}: {old:g} -> {price:g}")
        updated += 1
    if updated:
        block = "/*DATA_START*/ var RAW=" + json.dumps(raw, ensure_ascii=False, separators=(",", ":")) + "; /*DATA_END*/"
        s = s[:m.start()] + block + s[m.end():]
        asof = ar_digits(f"{today.day} {MONTHS[today.month-1]} {today.year}")
        s = re.sub(r'var ASOF="[^"]*"', f'var ASOF="{asof}"', s, 1)
        open(HTML, "w", encoding="utf8").write(s)
    summary = f"{today} updated {updated}/{len(tasks)} offers\n" + "\n".join(log)
    open(os.path.join(os.path.dirname(HTML), "last-run.txt"), "w", encoding="utf8").write(summary + "\n")
    print(summary)
    if updated == 0: sys.exit(1)   # makes the GitHub run show red when everything failed

if __name__ == "__main__": main()
