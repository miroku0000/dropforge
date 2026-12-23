import json
import time
import random
import sys
import os
import re
from crawlbase import CrawlingAPI
import hashlib
from bs4 import BeautifulSoup
from urllib.parse import urlparse, urlunparse
from scrape_amazon_batch import batch_manager

# Make stdout/stderr tolerate Unicode glyphs on the Windows cp1252 console.
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# Configuration
TOKEN_FILE = "crawlbase_creds.txt"
URL_FILE = "amazon_urls.txt"
OUTPUT_DIR = os.path.join("..", "data")
OUTPUT_FILE = os.path.join(OUTPUT_DIR, "listme.txt")
SUCCESS_FILE = os.path.join(OUTPUT_DIR, "normalizedamazonurls.txt")
FAILED_FILE = os.path.join(OUTPUT_DIR, "failedamazonurls.txt")
AMAZON_DIR = os.path.join(OUTPUT_DIR, "amazon")
CACHE_DIR = os.path.join(AMAZON_DIR, "cache")
BLACKLIST_FILE = os.path.join("..", "data", "blacklist.txt")

delay_between_requests = 1
CACHE_EXPIRATION = 12 * 3600  # 12 hours

def load_api_token(filename: str) -> str:
    try:
        with open(filename, "r") as f:
            token = f.readline().strip()
        if not token:
            print(f"Error: {filename} is empty or token not found.")
            sys.exit(1)
        return token
    except Exception as e:
        print(f"Error reading token from {filename}: {e}")
        sys.exit(1)

def clean_url(url: str) -> str:
    return url

def load_urls_from_file(filename: str) -> list[str]:
    try:
        with open(filename, "r") as f:
            urls = [clean_url(line.strip()) for line in f if line.strip()]
        if not urls:
            print(f"Error: No URLs found in {filename}.")
            sys.exit(1)
        return urls
    except Exception as e:
        print(f"Error reading URLs from {filename}: {e}")
        sys.exit(1)

def sanitize_filename(url: str) -> str:
    return hashlib.md5(url.encode("utf-8")).hexdigest()

def extract_rating_float(rating_string):
    try:
        return float(rating_string.split(" out")[0])
    except:
        return 0.0

def get_cache_filepath(url: str) -> str:
    filename = sanitize_filename(url) + ".json"
    return os.path.join(CACHE_DIR, filename)

def load_cached_response(url: str) -> dict | None:
    path = get_cache_filepath(url)
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r") as f:
            cached = json.load(f)
        timestamp = cached.get("timestamp", 0)
        if time.time() - timestamp < CACHE_EXPIRATION:
            print("CACHE HIT")
            body_str = cached.get("body", "")
            return {
                "status_code": cached.get("status_code"),
                "body": body_str.encode("utf-8"),
            }
    except Exception as e:
        print(f"Error loading cache for {url}: {e}")
    print("CACHE MISS")
    return None

def save_cached_response(url: str, res: dict) -> None:
    path = get_cache_filepath(url)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        body = res.get("body", b"")
        try:
            body_str = body.decode("utf-8")
        except UnicodeDecodeError:
            body_str = body.decode("utf-8", errors="ignore")
        cached = {
            "url": url,
            "status_code": res.get("status_code"),
            "body": body_str,
            "timestamp": time.time(),
        }
        with open(path, "w") as f:
            json.dump(cached, f)
    except Exception as e:
        print(f"Error saving cache for {url}: {e}")

def extract_amazon_asin(url):
    patterns = [
        r"/dp/([A-Z0-9]{10})",
        r"/gp/product/([A-Z0-9]{10})",
        r"/exec/obidos/ASIN/([A-Z0-9]{10})",
        r"/o/ASIN/([A-Z0-9]{10})",
        r"/gp/aw/d/([A-Z0-9]{10})",
    ]
    for pattern in patterns:
        match = re.search(pattern, url)
        if match:
            return match.group(1)
    return None

def normalize_amazon_url(url: str) -> str:
    asin = extract_amazon_asin(url)
    if asin:
        return f"https://www.amazon.com/dp/{asin}"
    else:
        return url

def scrape_amazon_with_crawlbase(url: str, api_token: str) -> dict:
    cached = load_cached_response(url)
    if cached:
        return cached

    api = CrawlingAPI({"token": api_token})
    
    try:
        response = api.get(url, {
            "ajax_wait": "true",
            "page_wait": "3000",
        })
        
        if response["status_code"] == 200:
            save_cached_response(url, response)
            return response
        else:
            return None
            
    except Exception as e:
        print(f"Error scraping {url}: {e}")
        return None

def extract_asins_from_browse_page(html: str) -> list[str]:
    """Extract all product ASINs from an Amazon browse/category page"""
    soup = BeautifulSoup(html, "html.parser")
    asins = set()
    
    # Method 1: Look for data-asin attributes
    elements_with_asin = soup.find_all(attrs={"data-asin": True})
    for element in elements_with_asin:
        asin = element.get("data-asin", "").strip()
        if asin and len(asin) == 10:
            asins.add(asin)
    
    # Method 2: Look for ASINs in product links
    links = soup.find_all("a", href=True)
    for link in links:
        href = link.get("href", "")
        asin = extract_amazon_asin(href)
        if asin:
            asins.add(asin)
    
    # Method 3: Look in s-result-item divs (search results)
    result_items = soup.find_all("div", {"class": re.compile("s-result-item")})
    for item in result_items:
        asin = item.get("data-asin", "").strip()
        if asin and len(asin) == 10:
            asins.add(asin)
    
    # Method 4: Look in sg-col-inner divs (newer layout)
    sg_items = soup.find_all("div", {"data-component-type": "s-search-result"})
    for item in sg_items:
        asin = item.get("data-asin", "").strip()
        if asin and len(asin) == 10:
            asins.add(asin)
    
    return list(asins)

def _price_to_float(text):
    """Parse a price like '$59.99' / '59' / '1,299.00' -> float, or None."""
    m = re.search(r"(\d[\d,]*\.?\d*)", text or "")
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", ""))
    except ValueError:
        return None

def extract_asin_prices_from_browse_page(html: str) -> dict:
    """Map ASIN -> price (float) for cards on a browse/category/bestseller page.
    Covers search-result cards (a-offscreen/a-price-whole) and the p13n grid used
    by Best Sellers / Movers & Shakers (p13n-sc-price). ASINs whose price can't be
    read are simply absent (callers treat absent as 'let through')."""
    soup = BeautifulSoup(html, "html.parser")
    prices = {}
    for card in soup.find_all(attrs={"data-asin": True}):
        asin = (card.get("data-asin") or "").strip()
        if len(asin) != 10 or asin in prices:
            continue
        el = (card.find("span", class_="a-offscreen")
              or card.find("span", class_="a-price-whole")
              or card.find("span", class_=re.compile("p13n-sc-price")))
        if el:
            p = _price_to_float(el.get_text())
            if p is not None:
                prices[asin] = p
    return prices

def extract_asin_titles_from_browse_page(html: str) -> dict:
    """Map ASIN -> card title on a browse/search page (h2 text, else the image
    alt). Used with the card price by the eBay market gate."""
    soup = BeautifulSoup(html, "html.parser")
    titles = {}
    for card in soup.find_all(attrs={"data-asin": True}):
        asin = (card.get("data-asin") or "").strip()
        if len(asin) != 10 or asin in titles:
            continue
        h2 = card.find("h2")
        t = h2.get_text(" ", strip=True) if h2 else ""
        if not t:
            img = card.find("img", alt=True)
            t = (img.get("alt") or "").strip() if img else ""
        if t:
            titles[asin] = t
    return titles

def is_product_page(url: str) -> bool:
    """Check if URL is likely a product page"""
    return bool(extract_amazon_asin(url))

def extract_amazon_details(html: str, url: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    
    # Extract product details as before
    asin = extract_amazon_asin(url)
    
    title_element = soup.find("span", id="productTitle")
    title = title_element.get_text(strip=True) if title_element else "N/A"
    
    price_element = soup.find("span", class_="a-price-whole") or soup.find("span", class_="a-price")
    if price_element:
        price_text = price_element.get_text(strip=True)
        price = re.sub(r"[^\d.]", "", price_text)
    else:
        price = "N/A"
    
    rating_element = soup.find("span", class_="a-icon-alt")
    if rating_element:
        rating_text = rating_element.get_text(strip=True)
        rating = extract_rating_float(rating_text)
    else:
        rating = 0.0
    
    review_count_element = soup.find("span", id="acrCustomerReviewText")
    if review_count_element:
        review_text = review_count_element.get_text(strip=True)
        review_count = re.sub(r"[^\d]", "", review_text)
    else:
        review_count = "0"
    
    image_element = soup.find("img", id="landingImage") or soup.find("img", class_="a-dynamic-image")
    image_url = image_element.get("src") if image_element else "N/A"
    
    return {
        "asin": asin,
        "title": title,
        "price": price,
        "rating": rating,
        "review_count": review_count,
        "image_url": image_url,
        "url": normalize_amazon_url(url),
    }

def save_to_listme_incremental(product_id: str):
    """Append a single product ID to listme.txt immediately"""
    with open(OUTPUT_FILE, "a") as f:
        f.write(product_id + "\n")

def save_asins_batch(asins: list[str]):
    """Save multiple ASINs to listme.txt"""
    with open(OUTPUT_FILE, "a") as f:
        for asin in asins:
            f.write(asin + "\n")


ASIN_SOURCE_FILE = os.path.join(OUTPUT_DIR, "asin_source.jsonl")


def log_asin_source(asins: list[str], url: str):
    """Record which search URL each queued ASIN came from, so search terms can later
    be judged by how their listings did on eBay. Best-effort; never raises."""
    try:
        day = time.strftime("%Y-%m-%d")
        with open(ASIN_SOURCE_FILE, "a", encoding="utf-8") as f:
            for asin in asins:
                f.write(json.dumps({"asin": asin, "url": url, "date": day}) + "\n")
    except Exception:
        pass


def _prefilter_asins(asins: list[str], titles: dict | None = None) -> list[str]:
    """Drop blacklisted / known-permanent-reject ASINs before they enter the
    upload queue -- saves scrape budget and wasted PriceYak list attempts. Uses
    the file-based lists only (no PriceYak token needed here); the submit-time
    prefilter in batch_uploader still does the live active-listing dedup.

    `titles` ({asin: title} read off the page) switches on the pre-submit title
    gate (title_gate.py): pesticides, radios, RF devices and banned product types
    are dropped HERE, because eBay hides them within minutes of creation and every
    later guard is too late. Until 2026-12-03 the titles were never passed."""
    try:
        from listing_prefilter import filter_asins
        from fcc_gate import ready
        kept, dropped = filter_asins(asins, token=None, titles=titles)
        if titles is not None:
            kept = [a for a in kept if titles.get(a) or ready([a], stage="scrape")]
        n = sum(len(v) for v in dropped.values())
        if n:
            summary = ", ".join(f"{len(v)} {k}" for k, v in dropped.items() if v)
            print(f"  Pre-filter: dropped {n}/{len(asins)} ({summary})")
        return kept
    except Exception as e:  # never let filtering break scraping
        print(f"  Pre-filter unavailable, holding batch ({type(e).__name__})")
        return []

# Bulk / case-quantity SKUs never convert on eBay (a 12-pack at $313 sits next to
# $15 singles) and each one burns $-cap that three fast items could use. The
# 2026-09-17 price sample's worst offenders were all of this shape.
_MULTIPACK_PATTERNS = [
    (re.compile(r"\b(?:set|pack|case|box|carton|lot|bundle)\s+of\s+(\d+)\b", re.I), 10),
    (re.compile(r"\b(\d+)\s*[- ]?(?:pack|pk|pcs|pieces|count|ct|rolls|bags|cans|bottles)\b", re.I), 10),
    (re.compile(r"\b\d{1,3},\d{3}\s*/?\s*(?:ct|count|pcs|pack|pk)\b", re.I), 0),   # "2,000/CT"
    (re.compile(r"\b\d+\s*/\s*(?:ct|pk|cs|bx|cn)\b", re.I), 0),                   # "96/CT"
    (re.compile(r"\b(?:bulk|wholesale|case\s+pack|master\s+case)\b", re.I), 0),
]


def is_multipack(title):
    """Return the matched text if the title looks like a bulk / case-quantity SKU."""
    t = title or ""
    for rx, min_n in _MULTIPACK_PATTERNS:
        m = rx.search(t)
        if not m:
            continue
        if min_n and m.groups() and m.group(1):
            try:
                if int(m.group(1)) < min_n:
                    continue
            except ValueError:
                pass
        return m.group(0)
    return None


def main():
    # Parse --min-price argument
    min_price = 0
    max_price = 0  # 0 = no upper bound
    max_urls = 0  # 0 = scrape the whole list
    def _val(i):
        """Value following argv[i], or None if it's missing / is itself a flag
        (an empty %MAX_PRICE% in airotate.bat produces '--max-price --max-urls')."""
        if i + 1 < len(sys.argv) and not sys.argv[i + 1].startswith('--'):
            return sys.argv[i + 1]
        print(f"[WARNING] {sys.argv[i]} given without a value -- ignoring it")
        return None
    # eBay market gate (market_gate.py): drop candidates whose projected eBay
    # price is more than gate_ratio x the median comparable eBay offer.
    # OPT-IN (--market-gate). The 2026-11-17 full-store scan found the title-match
    # ratio does not predict views or sales, so it must not filter by default.
    use_gate = '--market-gate' in sys.argv
    gate_ratio = None
    gate_totals = {}
    for i, arg in enumerate(sys.argv):
        if arg == '--gate-ratio' and _val(i) is not None:
            gate_ratio = float(_val(i))
        if arg == '--min-price' and _val(i) is not None:
            min_price = float(_val(i))
        if arg == '--max-price' and _val(i) is not None:
            max_price = float(_val(i))
        if arg == '--max-urls' and _val(i) is not None:
            max_urls = int(_val(i))

    print("Starting incremental Amazon scraper with batch processing...")
    if min_price > 0:
        print(f"Minimum price filter: ${min_price:.0f}")
    if max_price > 0:
        # Upper bound keeps new inventory in the cap-efficient band -- the store is
        # bound by eBay's total-listed-value limit, so cheap items = more listings.
        print(f"Maximum price filter: ${max_price:.0f}")

    market_gate = None
    if use_gate:
        try:
            import market_gate
            if gate_ratio is None:
                gate_ratio = market_gate.DEFAULT_RATIO
            print(f"eBay market gate: drop if projected eBay price > {gate_ratio}x median comparable")
        except Exception as e:  # never let the gate break scraping
            print(f"eBay market gate unavailable ({e}); scraping without it")
            market_gate = None

    # Initialize batch manager
    batch_manager.cleanup_files()

    # Load configuration
    api_token = load_api_token(TOKEN_FILE)
    urls = load_urls_from_file(URL_FILE)
    all_urls = list(urls)

    # Randomize the order of URLs to scrape
    random.shuffle(urls)

    # Optionally scrape only a random subset this run. This lets amazon_urls.txt
    # grow unbounded (cheap to add search terms) while bounding scrape cost: each
    # run hits a different random slice, so the whole list is covered over time.
    #
    # The draw leans toward eBay categories whose listings get opened by shoppers
    # (sourcing_weights.py, 2026-11-20): each URL's chance is proportional to its
    # category's on-eBay view rate, clamped to 0.4x-2.5x. Unmapped keywords and
    # curated pages keep weight 1.0, and --uniform restores the old draw.
    if max_urls > 0 and len(urls) > max_urls:
        total = len(urls)
        weighted = 0
        if '--uniform' not in sys.argv:
            try:
                import sourcing_weights
                weights = sourcing_weights.url_weights(urls)
                weighted = sum(1 for w in weights if abs(w - 1.0) > 0.02)
                if weighted:
                    urls = sourcing_weights.weighted_sample(urls, max_urls, weights)
            except Exception as e:  # never let weighting break scraping
                print(f"Sourcing weights skipped ({e})")
                weighted = 0
        if weighted:
            print(f"Sampling {max_urls} of {total} URLs this run "
                  f"(weighted by eBay category views; {weighted} URLs carry a weight)")
        else:
            urls = urls[:max_urls]
            print(f"Sampling {max_urls} of {total} URLs this run (random subset)")
    else:
        print(f"Randomized scraping order for {len(urls)} URLs")

    # Today's Zik trending niches are scraped first instead of waiting their turn in
    # the random draw (priority_terms.py, 2026-11-23). The draw's size is unchanged.
    try:
        import priority_terms
        urls, forced = priority_terms.put_first(urls, all_urls, priority_terms.load(), max_urls)
        if forced:
            print(f"Priority terms: {forced} trending searches run first")
    except Exception as e:  # never let this break scraping
        print(f"Priority terms skipped ({e})")

    # Create output directories
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    os.makedirs(AMAZON_DIR, exist_ok=True)
    os.makedirs(CACHE_DIR, exist_ok=True)
    
    # Clear listme.txt at start
    open(OUTPUT_FILE, "w").close()
    
    # Track results
    successful_urls = []
    failed_urls = []
    all_products = []
    total_asins_extracted = 0
    
    print(f"Processing {len(urls)} URLs...")
    
    for idx, url in enumerate(urls, 1):
        print(f"\n[{idx}/{len(urls)}] Processing: {url}")
        
        # Scrape the URL
        response = scrape_amazon_with_crawlbase(url, api_token)
        
        if response and response["status_code"] == 200:
            html = response["body"].decode("utf-8")
            
            # Check if this is a product page or browse page
            if is_product_page(url):
                # Handle as product page
                details = extract_amazon_details(html, url)
                
                if details.get("asin"):
                    # Check min/max price filter
                    if (min_price > 0 or max_price > 0) and details.get("price") and details["price"] != "N/A":
                        try:
                            product_price = float(details["price"])
                            if min_price > 0 and product_price < min_price:
                                print(f"✗ Skipped (${product_price:.2f} < ${min_price:.0f} min): {details['title'][:50]}...")
                                continue
                            if max_price > 0 and product_price > max_price:
                                print(f"✗ Skipped (${product_price:.2f} > ${max_price:.0f} max): {details['title'][:50]}...")
                                continue
                        except ValueError:
                            pass  # Can't parse price, let it through

                    mp = is_multipack(details.get("title"))
                    if mp:
                        print(f"✗ Skipped (bulk/multipack '{mp}'): {details['title'][:50]}...")
                        continue

                    # Skip ASINs PriceYak will predictably reject (blacklist / known permanent fail)
                    if not _prefilter_asins([details["asin"]]):
                        print(f"✗ Skipped (pre-filter): {details['asin']}")
                        continue

                    from fcc_gate import check
                    allowed, decision = check(details["asin"], details.get("title"), product_page=html)
                    if not allowed:
                        continue
                    if decision.startswith("FCC ID "):
                        details["fcc_verified_id"] = decision[7:]

                    if market_gate:
                        try:
                            pp = float(details["price"])
                        except (TypeError, ValueError):
                            pp = None
                        kept, counts = market_gate.filter_asins(
                            [details["asin"]], {details["asin"]: pp},
                            {details["asin"]: details.get("title")}, ratio=gate_ratio)
                        for k, v in counts.items():
                            gate_totals[k] = gate_totals.get(k, 0) + v
                        if not kept:
                            print(f"✗ Skipped (market gate: {market_gate.describe(counts)}): {details['title'][:50]}...")
                            continue

                    # Save to individual file
                    output_file = os.path.join(AMAZON_DIR, f"{details['asin']}.json")
                    with open(output_file, "w") as f:
                        json.dump(details, f, indent=2)

                    # Add to batch queue
                    batch_manager.add_scraped_item(details["url"], details)

                    # Immediately append to listme.txt
                    save_to_listme_incremental(details["asin"])

                    successful_urls.append(normalize_amazon_url(url))
                    all_products.append(details)

                    print(f"✓ Product page scraped: {details['title'][:50]}...")
                    print(f"  ASIN: {details['asin']}, Price: ${details.get('price', 'N/A')}")
                    total_asins_extracted += 1
            else:
                # Handle as browse/category page
                asins = extract_asins_from_browse_page(html)

                # Scrape-time price gate: curated pages (Best Sellers / Movers &
                # Shakers) can't carry an rh= price filter in the URL, so enforce
                # the band here using each card's listed price. ASINs whose price
                # can't be read are let through (parity with the product-page gate).
                card_prices = extract_asin_prices_from_browse_page(html) if asins else {}
                if asins and (min_price > 0 or max_price > 0):
                    before = len(asins)
                    asins = [a for a in asins
                             if card_prices.get(a) is None
                             or ((min_price <= 0 or card_prices[a] >= min_price)
                                 and (max_price <= 0 or card_prices[a] <= max_price))]
                    skipped = before - len(asins)
                    if skipped:
                        band = f"${min_price:.0f}-{max_price:.0f}" if max_price > 0 else f">=${min_price:.0f}"
                        print(f"  Price gate: skipped {skipped}/{before} card(s) outside {band}")

                # Drop blacklisted / known-permanent-reject ASINs before enqueue.
                if asins:
                    page_titles = extract_asin_titles_from_browse_page(html)
                    untitled = sum(1 for a in asins if not page_titles.get(a))
                    if untitled:
                        print(f"  Title gate: {untitled}/{len(asins)} card(s) had no readable title (source verification required)")
                    asins = _prefilter_asins(asins, page_titles)

                # eBay market gate, last: it spends eBay Browse quota, so only
                # on candidates that survived the free filters above.
                if asins and market_gate:
                    before = len(asins)
                    asins, counts = market_gate.filter_asins(
                        asins, card_prices, extract_asin_titles_from_browse_page(html), ratio=gate_ratio)
                    for k, v in counts.items():
                        gate_totals[k] = gate_totals.get(k, 0) + v
                    print(f"  Market gate: kept {len(asins)}/{before} ({market_gate.describe(counts)})")

                if asins:
                    print(f"✓ Browse page: Found {len(asins)} products")
                    print(f"  ASINs: {', '.join(asins[:5])}{'...' if len(asins) > 5 else ''}")
                    
                    # Save ASINs to listme.txt
                    save_asins_batch(asins)
                    log_asin_source(asins, url)

                    # Add each ASIN to batch queue
                    for asin in asins:
                        product_data = {
                            "asin": asin,
                            "title": page_titles.get(asin),
                            "url": f"https://www.amazon.com/dp/{asin}",
                            "source": "browse_page"
                        }
                        batch_manager.add_scraped_item(product_data["url"], product_data)
                    
                    successful_urls.append(url)
                    total_asins_extracted += len(asins)
                else:
                    print(f"✗ Browse page: No products found")
                    failed_urls.append(url)
        else:
            failed_urls.append(url)
            print(f"✗ Failed to scrape")
        
        # Add delay between requests
        if idx < len(urls):
            time.sleep(delay_between_requests)
    
    # Save summary files
    with open(SUCCESS_FILE, "w") as f:
        for url in successful_urls:
            f.write(url + "\n")
    
    with open(FAILED_FILE, "w") as f:
        for url in failed_urls:
            f.write(url + "\n")
    
    # Final status
    status = batch_manager.get_status()
    print("\n" + "="*50)
    print("SCRAPING COMPLETE")
    print(f"Successfully processed: {len(successful_urls)} URLs")
    print(f"Failed: {len(failed_urls)} URLs")
    print(f"Total ASINs extracted: {total_asins_extracted}")
    if market_gate:
        print(f"Market gate totals: {market_gate.describe(gate_totals) or 'nothing judged'}")
    print(f"Items ready for upload: {status['items_pending'] if status else 0}")
    print("="*50)

if __name__ == "__main__":
    main()