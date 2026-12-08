"""Store probe: checks which stores can be read politely (robots.txt, sitemap, Shopify/WooCommerce
product lists) from GitHub Actions. Reads a few pages per store only; changes no data.

    python probe/probe.py > probe-results.txt
"""
import json
import os
import re
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from sources.common import UA  # noqa: E402
from sources import extract  # noqa: E402
from sources.robots import Robots  # noqa: E402

SM = "{http://www.sitemaps.org/schemas/sitemap/0.9}"

# existing stores that gave no or few prices, plus new candidates (local and international)
EXISTING = ["daraz.pk", "symbios.pk", "homeshopping.pk", "shophive.com", "priceoye.pk", "telemart.pk",
            "highfy.pk", "galaxy.pk", "paklap.pk", "zahcomputers.pk", "hummart.com"]
LOCAL = ["alfatah.pk", "outfitters.com.pk", "servis.pk", "stylo.pk", "chasevalue.pk", "limelight.pk",
         "sapphireonline.pk", "junaidjamshed.com", "gulahmedshop.com", "dawlance.com.pk", "vmart.pk",
         "khaadi.com", "breakout.com.pk", "ndure.com", "bata.com.pk", "alkaramstudio.com", "nishatlinen.com",
         "bonanzasatrangi.com", "saeedghani.pk", "hushpuppies.com.pk", "metro-online.pk", "imtiaz.com.pk",
         "springs.com.pk", "xcessorieshub.pk", "hafeezcenter.pk", "rbtechngames.com", "interwood.pk",
         "habitt.com", "elo.pk", "jdot.com", "generation.com.pk", "beechtree.pk", "almirah.com.pk",
         "dermapk.com", "trendify.pk", "laam.pk", "mobilezmarket.com", "shopon.pk", "qmart.pk",
         "greenvalley.pk", "pakistanstationery.com", "readings.com.pk", "libertybooks.com", "babyplanet.pk",
         "toystore.pk", "hamdard.com.pk", "dvago.pk", "sehat.com.pk", "emart.pk", "orient.com.pk",
         "haier.com.pk", "pel.com.pk", "kenwood.com.pk", "anexpakistan.com", "westpointpakistan.com"]
INTL = ["ubuy.com.pk", "desertcart.pk", "aliexpress.com", "amazon.com", "amazon.ae", "ebay.com", "noon.com",
        "newegg.com", "banggood.com", "microless.com", "bhphotovideo.com", "walmart.com", "temu.com",
        "sharafdg.com", "carrefouruae.com", "jumia.com.eg", "lazada.com.my", "shein.com"]


def get(url, timeout=15):
    t = time.time()
    try:
        req = urllib.request.Request(url, headers={**UA, "Accept-Encoding": "gzip"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read(4_000_000)
            if r.headers.get("Content-Encoding") == "gzip" or body[:2] == b"\x1f\x8b":
                import gzip
                body = gzip.decompress(body)
            return r.status, body, r.geturl(), round(time.time() - t, 1)
    except urllib.error.HTTPError as e:
        return e.code, b"", url, round(time.time() - t, 1)
    except Exception as e:
        return type(e).__name__, b"", url, round(time.time() - t, 1)


def locs(body):
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return None, []
    return ("index" if root.tag.endswith("sitemapindex") else "urls"), [
        (e.text or "").strip() for e in root.iter(SM + "loc") if e.text]


def probe(domain):
    r = {"domain": domain}
    base = None
    for b in (f"https://www.{domain}", f"https://{domain}"):
        st, body, final, secs = get(b + "/robots.txt")
        r.setdefault("robots_try", []).append([b, st, secs])
        if st == 200 or st == 404:
            base = b
            text = body.decode("utf-8", "replace") if st == 200 else ""
            break
    if not base:
        r["verdict"] = "unreachable/refused"
        return r
    r["base"] = base
    rb = Robots(text)
    r["robots_allows_root"] = rb.allowed("/")
    r["crawl_delay"] = rb.crawl_delay
    r["robots_sitemaps"] = rb.sitemaps[:6]
    # Shopify product list
    st, body, _, _ = get(base + "/products.json?limit=250")
    if st == 200 and body[:1] == b"{":
        try:
            ps = json.loads(body).get("products", [])
            r["shopify"] = {"count_page1": len(ps), "allowed": rb.allowed("/products.json"),
                            "sample": [[p["title"], p["variants"][0]["price"] if p.get("variants") else None,
                                        p.get("product_type")] for p in ps[:3]]}
        except Exception as e:
            r["shopify"] = {"error": str(e)[:80]}
    # WooCommerce store API
    st, body, _, _ = get(base + "/wp-json/wc/store/v1/products?per_page=5")
    if st == 200 and body[:1] == b"[":
        try:
            ps = json.loads(body)
            r["woo"] = {"count": len(ps), "allowed": rb.allowed("/wp-json/"),
                        "sample": [[p["name"], (p.get("prices") or {}).get("price")] for p in ps[:3]]}
        except Exception as e:
            r["woo"] = {"error": str(e)[:80]}
    # sitemap: walk at most 6 files to find product URLs
    queue = list(rb.sitemaps) or [base + "/sitemap.xml"]
    seen, products, children = set(), [], []
    while queue and len(seen) < 6:
        sm = queue.pop(0)
        if sm in seen:
            continue
        seen.add(sm)
        st, body, _, _ = get(sm, timeout=30)
        kind, ls = locs(body) if st == 200 else (None, [])
        if kind == "index":
            children += ls[:40]
            good = [x for x in ls if re.search(r"product|item|catalog|pdp", x, re.I)]
            queue = good[:4] + queue
        elif kind == "urls":
            products += [x for x in ls if rb.allowed(urlparse(x).path or "/")]
    r["sitemap"] = {"files_read": len(seen), "children_sample": children[:12], "url_count": len(products),
                    "url_sample": products[:4]}
    # one product page: does our extractor find a price?
    cand = [u for u in products if re.search(r"product|/p/|-i\d+|\.html|/item", u)] or products[5:]
    if cand:
        u = cand[len(cand) // 2]
        st, body, _, secs = get(u)
        html = body.decode("utf-8", "replace")
        r["page"] = {"url": u, "status": st, "secs": secs, "bytes": len(body)}
        if st == 200:
            res, method, _ = extract.extract(html, u.rsplit("/", 1)[-1], None)
            r["page"]["price"] = res and res.get("price")
            r["page"]["method"] = method
            if not res:  # show where a price might be, for writing a store-specific reader
                r["page"]["price_hints"] = [m.group(0)[:120] for m in re.finditer(
                    r'.{0,40}(?:"price"|price_|Rs\.?\s?[\d,]{3,}|PKR\s?[\d,]{3,}).{0,60}', html)][:6]
    r["verdict"] = ("shopify" if r.get("shopify", {}).get("count_page1") else
                    "woo" if r.get("woo", {}).get("count") else
                    "sitemap+price" if r.get("page", {}).get("price") else
                    "sitemap-no-price" if products else "no-products")
    return r


def main():
    groups = [("existing", EXISTING), ("local", LOCAL), ("international", INTL)]
    with ThreadPoolExecutor(max_workers=16) as ex:
        out = {g: list(ex.map(probe, ds)) for g, ds in groups}
    for g, rs in out.items():
        print(f"\n===== {g}")
        for r in rs:
            print(f"{r['domain']:24} {r['verdict']}")
    print("\n===== details")
    print(json.dumps(out, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
