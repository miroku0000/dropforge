"""
Alternate-source lookup for orders Amazon refuses to fulfil.

When PriceYak fails an order with failure_reason "item_not_supported" the
Amazon managed account will never buy that ASIN -- but the BUYER still wants
the item and the eBay order is still open. This module answers one question:

    "Where else can I buy this exact item, right now, and for how much?"

It returns raw OFFERS. It does no economics (that is alt_fulfill.py) and it
NEVER orders anything.

Sources implemented here, all reusing scrapers that already exist in the repo:

    ebay       eBay Browse API item_summary/search    (ebay_limits._load_token)
               -> price, shipping cost, seller, and (when eBay supplies it) a
                  min/max estimated delivery date. The only source that hands
                  us a delivery estimate for free.
    newegg     Crawlbase + scrape_newegg_incremental helpers
    homedepot  Crawlbase + scrape_homedepot_incremental Apollo-state parser
    amazon_retail
               Crawlbase fetch of the ASIN's normal /dp page, reusing
               scrape_amazon_incremental's cache -> buybox price, stock and a
               real delivery date. item_not_supported is a restriction on the
               PriceYak MANAGED account, not on Amazon, so the item is often
               sitting there buyable at retail.

Sources deliberately NOT implemented (no scraper exists in this repo, and
inventing one here would be guesswork): Walmart, Target, Best Buy, Costco.
See UNAVAILABLE_SOURCES -- callers surface that list so the gap stays visible
instead of silently looking like "no offers found".

Every search returns (offers, note). `note` is a human-readable string saying
what actually happened -- "3 offers", "search returned no products",
"crawlbase fetch failed", "no crawlbase token". An empty result is always
reported as an empty result; nothing is ever fabricated.

Usage:
    from alt_source import search_all
    offers, notes = search_all(query="Lortsybab 2-in-1 Baby Stroller",
                               asin="B0BYYQNFZ9", brand="Lortsybab")
"""

import re
import html as _html
import logging
from dataclasses import dataclass, field, asdict

import requests

log = logging.getLogger(__name__)

CRAWLBASE_TOKEN_FILE = "crawlbase_creds.txt"
BROWSE_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"

# Retailers with no scraper in this repo. Reported, never faked.
UNAVAILABLE_SOURCES = {
    "walmart":  "no scraper in repo; walmart.com is behind PerimeterX/Akamai",
    "target":   "no scraper in repo; RedSky API needs a key we do not have",
    "bestbuy":  "no scraper in repo; Best Buy dev API keys closed to new signups",
    "costco":   "no scraper in repo; membership-gated pricing, no public catalog",
}

# Title words that carry no matching signal.
STOP = set("the a an and or of for with to in on by new set pcs pc pack piece pieces "
           "size large small medium men women mens womens inch oz lb ct count "
           "free shipping brand original genuine oem us usa".split())


# --------------------------------------------------------------------- model
@dataclass
class Offer:
    """One purchasable offer for (what we believe is) the same item."""
    source: str                     # amazon_retail | ebay | newegg | homedepot
    source_id: str                  # itemId / item number / HD itemId / ASIN
    title: str
    url: str
    price: float                    # item price, USD, one unit
    shipping: float = 0.0           # shipping cost to the buyer, USD (0 = free)
    seller: str = ""
    condition: str = ""
    min_delivery: str = ""          # ISO8601 or "" when the source does not say
    max_delivery: str = ""
    in_stock: bool = True
    match: float = 0.0              # 0..1 title similarity, filled by score_offers
    # Where each fact came from. "observed" = read off the source's own page;
    # anything else names the assumption. Printed in every ticket so a modelled
    # number is never mistaken for a measured one.
    provenance: str = ""
    raw: dict = field(default_factory=dict)

    def to_dict(self):
        d = asdict(self)
        d.pop("raw", None)
        return d


# ------------------------------------------------------------------ matching
def tokens(text):
    t = re.sub(r"[^A-Za-z0-9 ]+", " ", (text or "").lower())
    return {w for w in t.split() if len(w) > 1 and w not in STOP}


def match_score(want, got):
    """Token overlap of two titles, 0..1. Normalised by the SHORTER token set so
    a verbose marketplace title is not punished for being verbose."""
    a, b = tokens(want), tokens(got)
    if not a or not b:
        return 0.0
    return len(a & b) / float(min(len(a), len(b)))


def score_offers(offers, query, brand="", min_match=0.35, require_brand=True):
    """Annotate each offer with .match and drop the ones that are clearly a
    different product. Buying the WRONG item is worse than buying nothing, so
    this is intentionally strict: when we know the brand, the candidate title
    must contain it."""
    kept = []
    b = (brand or "").strip().lower()
    for o in offers:
        o.match = round(match_score(query, o.title), 3)
        if require_brand and b and b not in (o.title or "").lower():
            continue
        if o.match < min_match:
            continue
        kept.append(o)
    kept.sort(key=lambda x: -x.match)
    return kept


# ------------------------------------------------------------------- helpers
def crawlbase_token(path=CRAWLBASE_TOKEN_FILE):
    try:
        with open(path) as f:
            return f.readline().strip() or None
    except OSError:
        return None


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------- eBay
def search_ebay(query, ebay_token, limit=25, category_id=None, exclude_sellers=()):
    """Comparable NEW fixed-price offers from other eBay sellers.

    Same Browse endpoint ai_ebay_price_competitiveness.browse_prices uses, but
    we need the whole offer (shipping, seller, delivery window), not just the
    price, so the call is made here rather than reusing that helper.
    """
    h = {"Authorization": "Bearer " + ebay_token, "Accept": "application/json",
         "X-EBAY-C-MARKETPLACE-ID": "EBAY_US"}
    params = {"q": query, "limit": limit,
              "filter": "buyingOptions:{FIXED_PRICE},conditions:{NEW},deliveryCountry:US"}
    if category_id:
        params["category_ids"] = str(category_id)
    try:
        r = requests.get(BROWSE_URL, headers=h, params=params, timeout=40)
    except Exception as e:
        return [], "browse request failed: {}".format(e)
    if r.status_code != 200:
        return [], "browse HTTP {}".format(r.status_code)
    summaries = r.json().get("itemSummaries") or []
    if not summaries:
        return [], "browse returned 0 items"

    bad = {s.lower() for s in exclude_sellers if s}
    offers = []
    for it in summaries:
        price = _f((it.get("price") or {}).get("value"))
        if price is None:
            continue
        seller = ((it.get("seller") or {}).get("username") or "")
        if seller.lower() in bad:
            continue          # never "source" from ourselves
        ship, mind, maxd = 0.0, "", ""
        for so in (it.get("shippingOptions") or []):
            sc = _f((so.get("shippingCost") or {}).get("value"))
            if sc is not None:
                ship = sc
            mind = so.get("minEstimatedDeliveryDate") or ""
            maxd = so.get("maxEstimatedDeliveryDate") or ""
            break
        offers.append(Offer(
            source="ebay", source_id=str(it.get("itemId") or ""),
            title=it.get("title") or "", url=it.get("itemWebUrl") or "",
            price=price, shipping=ship, seller=seller,
            condition=it.get("condition") or "",
            min_delivery=mind, max_delivery=maxd, raw=it,
        ))
    return offers, "{} offer(s) from {} browse result(s)".format(len(offers), len(summaries))


# -------------------------------------------------------------------- Newegg
def search_newegg(query, cb_token, max_items=12):
    """Newegg search page via Crawlbase, reusing the incremental scraper's
    item-number and price-card parsers."""
    if not cb_token:
        return [], "no crawlbase token"
    try:
        from scrape_newegg_incremental import (
            scrape_newegg_with_crawlbase, extract_item_prices_from_browse_page,
            extract_newegg_item)
    except Exception as e:
        return [], "newegg scraper import failed: {}".format(e)

    url = "https://www.newegg.com/p/pl?d=" + requests.utils.quote(query)
    res = scrape_newegg_with_crawlbase(url, cb_token)
    if not res:
        return [], "crawlbase fetch failed"
    body = res.get("body", b"")
    html = body.decode("utf-8", "ignore") if isinstance(body, bytes) else str(body)
    prices = extract_item_prices_from_browse_page(html)
    if not prices:
        return [], "search page had no priced product cards"

    # Titles live on the same card as the item number; pull them so the
    # matcher has something to work with.
    titles = {}
    try:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html, "html.parser")
        for a in soup.select("a.item-title"):
            it = extract_newegg_item(a.get("href") or "")
            if it and it not in titles:
                titles[it] = a.get_text(strip=True)
    except Exception:
        pass

    offers = []
    for item, price in list(prices.items())[:max_items]:
        offers.append(Offer(
            source="newegg", source_id=item, title=titles.get(item, ""),
            url="https://www.newegg.com/p/{}".format(item), price=float(price),
            shipping=0.0, seller="Newegg",
        ))
    unnamed = sum(1 for o in offers if not o.title)
    note = "{} offer(s)".format(len(offers))
    if unnamed:
        note += " ({} with no readable title -- cannot be match-scored)".format(unnamed)
    return offers, note


# ---------------------------------------------------------------- Home Depot
def search_homedepot(query, cb_token, max_items=12):
    """Home Depot search via Crawlbase + the Apollo-state parser already used
    by scrape_homedepot_incremental."""
    if not cb_token:
        return [], "no crawlbase token"
    try:
        from scrape_homedepot_incremental import fetch, apollo_state, product_records
    except Exception as e:
        return [], "homedepot scraper import failed: {}".format(e)

    url = "https://www.homedepot.com/s/" + requests.utils.quote(query)
    html = fetch(url, cb_token)
    if not html:
        return [], "crawlbase fetch failed"
    recs = product_records(apollo_state(html))
    if not recs:
        return [], "no products in Apollo state (search page empty or blocked)"

    offers = []
    for r in recs[:max_items]:
        if r.get("price") is None:
            continue
        # Only ship-to-home items can reach a buyer's address at all.
        if not r.get("ship_to_home"):
            continue
        offers.append(Offer(
            source="homedepot", source_id=r["hd_item"], title=r["title"], url=r["url"],
            price=float(r["price"]),
            shipping=0.0 if r.get("ship_free") else float(r.get("ship_charge") or 0.0),
            seller="Home Depot",
            in_stock=not (r.get("discontinued") or r.get("backordered")),
            raw=r,
        ))
    if not offers:
        return [], "{} product(s) found but none ship-to-home with a price".format(len(recs))
    return offers, "{} offer(s) from {} product(s)".format(len(offers), len(recs))


# ------------------------------------------------------- Amazon retail offer
# The buybox offer on the normal product page. The "all offers" (aod) ajax
# endpoint was tried first and is a dead end -- through Crawlbase it returns a
# 2,296-byte stub with zero offer blocks (measured 2026-09-23 on B0BYYQNFZ9),
# while the plain /dp page comes back complete at ~2.3 MB. So this reads the
# buybox, which is the offer that matters anyway.
_DP_PRICE = re.compile(r'id="corePrice_feature_div".{0,4000}?class="a-offscreen">\$([\d,]+\.\d{2})', re.S)
# Fallback when the buybox markup is laid out too loosely for the window above
# (measured on B0HBBY3RW1: corePrice_feature_div is present but the price sits
# well past 900 chars). The FIRST a-offscreen price on the page is the buybox
# price; later ones are the strike-through list price and faceout prices.
_DP_PRICE_ANY = re.compile(r'class="a-offscreen">\$([\d,]+\.\d{2})')
_DP_TITLE = re.compile(r'id="productTitle"[^>]*>\s*(.{5,200}?)\s*<', re.S)
# Read stock from the availability block ONLY. Never test for the literal
# "Currently unavailable": it appears on EVERY product page inside two JS string
# tables ("currentlyUnavailableMessage", "currentlyUnavailablePopOverStringValue")
# and would mark in-stock items as dead.
_DP_STOCK = re.compile(r'primary-availability-message"[^>]*>\s*([^<]{2,60})', re.S)
_DP_SHIPSFROM = re.compile(r'Ships from</span>\s*</div>\s*<div[^>]*>\s*([^<]{2,40}?)\s*</div>', re.S)
# Two ways Amazon states the delivery date; the data attribute is the sturdier
# of the pair, the visible "FREE delivery <b>Tuesday, September 29</b>" the more
# common. Try the attribute first.
_DP_DELIVERY_ATTR = re.compile(r'data-csa-c-delivery-time="([^"]{5,40})"')
_DP_DELIVERY = re.compile(r'delivery[^<]{0,20}<span class="a-text-bold">([^<]{5,40})</span>', re.I)
_MONTHS = {m: i + 1 for i, m in enumerate(
    "january february march april may june july august september october november december".split())}


def parse_delivery_date(text, now=None):
    """'Tuesday, September 29' -> ISO8601. Amazon omits the year, so the year is
    whichever one puts the date in the future. Returns '' when unparseable."""
    from datetime import datetime, timezone
    now = now or datetime.now(timezone.utc)
    m = re.search(r"([A-Za-z]+)\s+(\d{1,2})\b", text or "")
    if not m:
        return ""
    mon = _MONTHS.get(m.group(1).strip().lower())
    if not mon:
        return ""
    day = int(m.group(2))
    for year in (now.year, now.year + 1):
        try:
            d = datetime(year, mon, day, 7, 0, 0, tzinfo=timezone.utc)
        except ValueError:
            return ""
        if d >= now:
            return d.isoformat().replace("+00:00", "Z")
    return ""


def search_amazon_retail(asin, cb_token, now=None):
    """The retail Amazon buybox offer for the blocked ASIN.

    Worth checking precisely BECAUSE the order failed: item_not_supported is a
    restriction on the PriceYak/ZMA managed account, not a statement that the
    product is unavailable. Randy has already resolved cases this way by hand
    -- PriceYak order UHDWuTWdcmiEQchhffLgHn carries the note "Ordered manually
    52.43 on amazon" for an ASIN whose managed-account order was refused.
    """
    if not cb_token:
        return [], "no crawlbase token"
    if not asin:
        return [], "no ASIN"
    try:
        from scrape_amazon_incremental import scrape_amazon_with_crawlbase
    except Exception as e:
        return [], "amazon scraper import failed: {}".format(e)

    # Reuses the incremental scraper's 12h disk cache, so re-running a case
    # inside the same day costs no extra Crawlbase credits.
    res = scrape_amazon_with_crawlbase("https://www.amazon.com/dp/{}".format(asin), cb_token)
    if not res:
        return [], "crawlbase fetch failed"
    body = res.get("body", b"")
    html = body.decode("utf-8", "ignore") if isinstance(body, bytes) else str(body)

    mp = _DP_PRICE.search(html)
    price_how = "corePrice"
    if not mp:
        mp = _DP_PRICE_ANY.search(html)
        price_how = "first a-offscreen"
    if not mp:
        stock = _DP_STOCK.search(html)
        if stock:
            return [], "product page has no buybox price (availability: {})".format(stock.group(1).strip())
        return [], "product page had no parseable buybox price"

    mt = _DP_TITLE.search(html)
    ms = _DP_STOCK.search(html)
    stock_text = (ms.group(1).strip() if ms else "")
    mf = _DP_SHIPSFROM.search(html)
    md = _DP_DELIVERY_ATTR.search(html) or _DP_DELIVERY.search(html)
    eta = parse_delivery_date(md.group(1), now) if md else ""

    offer = Offer(
        source="amazon_retail", source_id=asin,
        title=_html.unescape(mt.group(1).strip()) if mt else "",
        url="https://www.amazon.com/dp/{}".format(asin),
        price=float(mp.group(1).replace(",", "")), shipping=0.0,
        seller=(mf.group(1).strip() if mf else "Amazon"),
        max_delivery=eta,
        in_stock=("in stock" in stock_text.lower()) or not stock_text,
    )
    note = "buybox ${:.2f} (via {})".format(offer.price, price_how)
    if stock_text:
        note += ", {}".format(stock_text)
    note += ", ETA {}".format(eta[:10] if eta else "not stated")
    return [offer], note


# -------------------------------------------- Amazon alternate-ASIN search
# THE GAP THIS CLOSES
#   search_amazon_retail() looks the blocked ASIN up by id, so it always returns
#   the SAME ASIN -- and the substitute mechanism correctly refuses to swap a
#   listing to the product it already points at. For item_not_supported (a
#   restriction on the managed account, not on the product) what we actually need
#   is a DIFFERENT ASIN for the IDENTICAL item: the same thing listed again by
#   another seller, which Amazon is full of.
#
# THE DANGER
#   Amazon search is a relevance engine, not an equality engine. Ask it for a
#   stroller and it will happily return a stroller ORGANISER, a rain cover, or a
#   different stroller entirely. Shipping the wrong item to a buyer is far worse
#   than shipping nothing: it is a return, a refund, a defect and a negative.
#   So every filter below is biased to REJECT, and a rejection is always logged
#   with its reason rather than silently dropped.
#
# TWO-STAGE, because /dp/ fetches cost Crawlbase credits:
#   stage 1  one search-page fetch -> cheap reject on the card title
#   stage 2  a /dp/ fetch for the few survivors -> authoritative title, buybox
#            price, stock and delivery date, all OBSERVED
_S_CARD = re.compile(r'data-component-type="s-search-result"')
_ACCESSORY_PHRASES = (
    "compatible with", "replacement for", "fits ", "for use with", "designed for",
    "case for", "cover for", "screen protector", "accessory for", "accessories for",
    "compatible for", "replacement part", "spare part", "adapter for", "mount for",
)
# Tokens that look like a model designation: they mix letters and digits
# ("3S", "990", "UPS15", "B0F27"). Two listings of the same product almost always
# share these; a different product almost never does.
_MODEL_TOKEN = re.compile(r"^(?=.*\d)[a-z0-9\-]{2,}$", re.I)


def model_tokens(title):
    """Model-ish tokens in a title, lowercased."""
    out = set()
    for w in re.sub(r"[^A-Za-z0-9\- ]+", " ", title or "").split():
        if _MODEL_TOKEN.match(w) and not w.isdigit():
            out.add(w.lower())
        elif w.isdigit() and len(w) >= 3:
            out.add(w.lower())
    return out


_PACK_N = (
    re.compile(r"\b(?:set|pack|case|box|carton|lot|bundle)\s+of\s+(\d+)\b", re.I),
    re.compile(r"\b(\d+)\s*[- ]?(?:pack|pk|pcs|pieces|count|ct)\b", re.I),
)


def pack_quantity(title):
    """How many units the title says are in the box. 1 when it does not say.

    scrape_amazon_incremental.is_multipack() only flags BULK (>= 10) because its
    job is keeping case-quantity SKUs out of the store. For substitution ANY
    difference matters: shipping a 4-pack to someone who bought one is the wrong
    item, so this compares exact counts instead.
    """
    for rx in _PACK_N:
        m = rx.search(title or "")
        if m:
            try:
                n = int(m.group(1))
                if 1 <= n <= 9999:
                    return n
            except ValueError:
                pass
    return 1


def is_same_product(want_title, got_title, brand="", min_match=0.75,
                    want_multipack=None, price=None, ref_price=None,
                    price_band=(0.5, 1.8)):
    """(ok, why_not). Deliberately strict -- see the note above.

    Every check answers "could this plausibly be a DIFFERENT product?" and any
    yes is fatal. `why_not` is surfaced in the source note so a good candidate
    lost to an over-tight filter is visible rather than invisible.
    """
    got_l = (got_title or "").lower()
    if not got_l:
        return False, "candidate has no title"
    if brand and brand.strip().lower() not in got_l:
        return False, "brand {!r} missing from the title".format(brand)
    for phrase in _ACCESSORY_PHRASES:
        if phrase in got_l:
            return False, "looks like an accessory/compatible part ({!r})".format(phrase.strip())
    score = match_score(want_title, got_title)
    if score < min_match:
        return False, "title similarity {:.2f} < {:.2f}".format(score, min_match)
    want_models = model_tokens(want_title)
    if want_models:
        got_models = model_tokens(got_title)
        if not (want_models & got_models):
            return False, "no model token in common (wanted one of {})".format(
                ", ".join(sorted(want_models)[:5]))
    # Exact pack-count equality. A 4-pack is not a substitute for a single, even
    # though the scraper's bulk filter (>= 10) ignores both.
    want_n, got_n = pack_quantity(want_title), pack_quantity(got_title)
    if want_n != got_n:
        return False, "pack quantity differs (want {}, candidate {})".format(want_n, got_n)
    if want_multipack is not None:
        try:
            from scrape_amazon_incremental import is_multipack
        except Exception:
            is_multipack = lambda t: None
        got_multi = bool(is_multipack(got_title))
        if got_multi != bool(want_multipack):
            return False, "bulk/multipack mismatch (want multipack={})".format(bool(want_multipack))
    if price is not None and ref_price:
        lo, hi = price_band
        if not (ref_price * lo <= price <= ref_price * hi):
            return False, ("price ${:.2f} outside {:.0%}-{:.0%} of the reference "
                           "${:.2f} -- probably a different item".format(
                               price, lo, hi, ref_price))
    return True, ""


def variation_info(html, original_asin=""):
    """(has_variants, dimensions, siblings, original_is_sibling) for a /dp/ page.

    WHY THIS MATTERS MORE THAN IT LOOKS. On Amazon, a different SELLER of the
    same product shares the SAME ASIN -- that is what the catalogue is for. So a
    DIFFERENT ASIN with the same title is almost never "another seller's listing
    of the identical item"; it is usually a colour/size VARIANT, or a duplicate
    listing of a variant family.

    Measured on the real case (2026-09-23): searching the Lortsybab stroller
    title surfaced B0BYYQMF45 and B0C6FGLLTB, both titled identically to the
    blocked B0BYYQNFZ9, both $149.99, both in stock -- and both members of a
    variation family whose dimensions are {"color_name": ["Black", "grey"]}.
    The title does not say which colour. Substituting one would have been a
    coin-flip on shipping the buyer the wrong colour.

    So a candidate carrying variation dimensions is rejected by default. Only
    allow_variants=True lets it through, and even then the ticket says so.
    """
    m = re.search(r'"dimensionValuesDisplayData"\s*:\s*\{', html or "")
    siblings = []
    if m:
        i = html.index("{", m.end() - 1)
        depth, j = 0, i
        while j < len(html):
            if html[j] == "{":
                depth += 1
            elif html[j] == "}":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        siblings = re.findall(r'"(B0[A-Z0-9]{8})"\s*:', html[i:j + 1])
    dims = []
    mv = re.search(r'"variationValues"\s*:\s*(\{.{0,400}?\})', html or "", re.S)
    if mv:
        dims = re.findall(r'"([a-z_]+)"\s*:', mv.group(1))
    has = bool(dims or len(siblings) > 1)
    orig_sib = bool(original_asin and original_asin.upper() in [s.upper() for s in siblings])
    return has, dims, siblings, orig_sib


def _search_cards(html):
    """(asin, title, price, prime) per Amazon search-result card."""
    try:
        from bs4 import BeautifulSoup
    except Exception:
        return []
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for card in soup.find_all("div", attrs={"data-component-type": "s-search-result"}):
        asin = (card.get("data-asin") or "").strip()
        if len(asin) != 10:
            continue
        h2 = card.find("h2")
        title = h2.get_text(strip=True) if h2 else ""
        if not title:
            sp = card.select_one("span.a-size-medium, span.a-size-base-plus")
            title = sp.get_text(strip=True) if sp else ""
        pel = card.find("span", class_="a-offscreen")
        price = _f(re.sub(r"[^\d.]", "", pel.get_text())) if pel else None
        prime = bool(card.select_one("i.a-icon-prime, [aria-label*='Prime']"))
        out.append((asin, title, price, prime))
    return out


def search_amazon_alternates(title, exclude_asin="", cb_token=None, brand="",
                             ref_price=None, max_candidates=3, min_match=0.75,
                             query_words=10, now=None, allow_variants=False):
    """Other ASINs for the IDENTICAL product. Returns (offers, note).

    offers carry provenance "observed ..." because every field on them is read
    off that ASIN's own product page, not modelled.
    """
    if not cb_token:
        return [], "no crawlbase token"
    if not title:
        return [], "no title to search on"
    try:
        from scrape_amazon_incremental import scrape_amazon_with_crawlbase, is_multipack
    except Exception as e:
        return [], "amazon scraper import failed: {}".format(e)

    # Amazon's relevance drops off with very long queries, so search on the
    # leading meaningful words rather than the whole marketplace title.
    words = [w for w in re.sub(r"[^A-Za-z0-9 ]+", " ", title).split() if w.lower() not in STOP]
    query = " ".join(words[:query_words])
    url = "https://www.amazon.com/s?k=" + requests.utils.quote(query)
    res = scrape_amazon_with_crawlbase(url, cb_token)
    if not res:
        return [], "crawlbase fetch failed for the search page"
    body = res.get("body", b"")
    html = body.decode("utf-8", "ignore") if isinstance(body, bytes) else str(body)

    cards = _search_cards(html)
    if not cards:
        return [], "search page returned no parseable result cards (query: {!r})".format(query)

    want_multi = bool(is_multipack(title))
    rejects, shortlist = [], []
    for asin, card_title, price, prime in cards:
        if exclude_asin and asin.upper() == exclude_asin.upper():
            continue                              # the blocked ASIN itself
        ok, why = is_same_product(title, card_title, brand, min_match,
                                  want_multi, price, ref_price)
        if not ok:
            rejects.append("{}: {}".format(asin, why))
            continue
        shortlist.append((asin, card_title, price, prime))
        if len(shortlist) >= max_candidates:
            break

    if not shortlist:
        note = "{} card(s) searched, none is the identical product".format(len(cards))
        if rejects:
            note += " -- e.g. " + "; ".join(rejects[:3])
        return [], note

    # Stage 2: confirm each survivor on its OWN product page.
    offers, confirmed, dropped = [], 0, []
    for asin, card_title, card_price, prime in shortlist:
        got, _n = search_amazon_retail(asin, cb_token, now=now)
        if not got:
            dropped.append("{}: no buybox on its product page".format(asin))
            continue
        o = got[0]
        ok, why = is_same_product(title, o.title or card_title, brand, min_match,
                                  want_multi, o.price, ref_price)
        if not ok:
            dropped.append("{}: rejected on its own page ({})".format(asin, why))
            continue

        # Variation check -- the big false-positive class. See variation_info().
        res2 = scrape_amazon_with_crawlbase("https://www.amazon.com/dp/{}".format(asin), cb_token)
        vhtml = ""
        if res2:
            vb = res2.get("body", b"")
            vhtml = vb.decode("utf-8", "ignore") if isinstance(vb, bytes) else str(vb)
        has_var, dims, sibs, orig_sib = variation_info(vhtml, exclude_asin)
        if has_var and not allow_variants:
            dropped.append(
                "{}: belongs to a variation family ({}) so the title cannot prove it is the "
                "SAME {} the buyer bought -- rejected (use --allow-variants to override)".format(
                    asin, "/".join(dims) or "{} siblings".format(len(sibs)),
                    "/".join(dims) or "variant"))
            continue
        o.source = "amazon_alt"
        o.raw = dict(o.raw or {}, variation_dims=dims, variation_siblings=sibs,
                     original_is_sibling=orig_sib)
        o.match = round(match_score(title, o.title or card_title), 3)
        o.provenance = (
            "observed -- price, stock and ETA read from amazon.com/dp/{}{}{}".format(
                asin,
                "; Prime badge on the search card" if prime else "",
                "; VARIANT RISK: variation family {}".format("/".join(dims)) if has_var else
                "; no variation family (title identifies it unambiguously)"))
        o.raw = dict(o.raw or {}, prime=prime, card_title=card_title, card_price=card_price)
        offers.append(o)
        confirmed += 1

    note = "{} confirmed alternate ASIN(s) from {} card(s)".format(confirmed, len(cards))
    if rejects:
        note += "; {} rejected on the search card".format(len(rejects))
    if dropped:
        note += "; " + "; ".join(dropped[:2])
    if not offers:
        note += " -- nothing survived product-page confirmation"
    return offers, note


def rank_alternates(offers, promised=None):
    """Rank confirmed alternates: identity first, then price, then speed/stock.

    Identity leads because a 0.95-match at $70 is worth more than a 0.78-match at
    $65 -- the cheaper one is likelier to be a different product, and that error
    is expensive. Within a similarity band, prefer cheaper, in-stock, Prime, and
    an earlier ETA.
    """
    def key(o):
        band = -round(o.match, 1)                  # 0.1 similarity bands
        return (band, o.price + o.shipping, not o.in_stock,
                not (o.raw or {}).get("prime"), o.max_delivery or "9999")
    return sorted(offers, key=key)


# ------------------------------------------------------------------ fan-out
DEFAULT_SOURCES = ("amazon_retail", "amazon_alt", "ebay", "newegg", "homedepot")


def search_all(query, asin="", brand="", ebay_token=None, cb_token=None,
               sources=DEFAULT_SOURCES, category_id=None, exclude_sellers=(),
               min_match=0.35, require_brand=True, ref_price=None,
               allow_variants=False):
    """Search every enabled source. Returns (offers, notes).

    notes maps source -> what happened, including the sources we cannot search
    at all (UNAVAILABLE_SOURCES), so "nothing found" is never confused with
    "never looked".
    """
    offers, notes = [], {}
    for src in sources:
        try:
            if src == "ebay":
                if not ebay_token:
                    got, note = [], "no eBay token"
                else:
                    got, note = search_ebay(query, ebay_token, category_id=category_id,
                                            exclude_sellers=exclude_sellers)
            elif src == "newegg":
                got, note = search_newegg(query, cb_token)
            elif src == "homedepot":
                got, note = search_homedepot(query, cb_token)
            elif src == "amazon_retail":
                got, note = search_amazon_retail(asin, cb_token)
            elif src == "amazon_alt":
                got, note = search_amazon_alternates(
                    query, exclude_asin=asin, cb_token=cb_token, brand=brand,
                    ref_price=ref_price, min_match=max(min_match, 0.75),
                    allow_variants=allow_variants)
            else:
                got, note = [], "unknown source"
        except Exception as e:                       # never let one source kill the run
            got, note = [], "error: {}".format(e)
        # The retail offer is looked up BY ASIN, so it is the same product by
        # construction -- title matching would only add a way to be wrong.
        if src == "amazon_retail":
            for o in got:
                o.match = 1.0
                o.provenance = o.provenance or "observed -- amazon.com product page"
            kept = got
        elif src == "amazon_alt":
            # Already vetted by is_same_product() on both the search card AND the
            # candidate's own product page, with a stricter bar than score_offers
            # uses. Re-running the loose filter here could only weaken it.
            kept = rank_alternates(got)
        else:
            kept = score_offers(got, query, brand, min_match, require_brand)
        dropped = len(got) - len(kept)
        notes[src] = note + ("; {} dropped as a different product".format(dropped) if dropped else "")
        offers.extend(kept)

    for src, why in UNAVAILABLE_SOURCES.items():
        notes[src] = "NOT SEARCHED -- " + why
    return offers, notes
