import asyncio
import re
from datetime import datetime, timezone
from urllib.parse import parse_qs, quote_plus, urljoin, urlparse

from apify import Actor
from bs4 import BeautifulSoup
from curl_cffi.requests import Session

APMEX_HOST = 'www.apmex.com'
APMEX_HOSTS = {'apmex.com', 'www.apmex.com'}
SEARCH_URL_TEMPLATE = 'https://www.apmex.com/search?q={query}'

# Unbxd search API (APMEX uses Unbxd for client-side search rendering)
UNBXD_API_KEY = '6c75a24fd9b5c369578cc79d061f070b'
UNBXD_SITE_KEY = 'prod-apmex807791568789776'
UNBXD_SEARCH_URL = f'https://search.unbxd.io/{UNBXD_API_KEY}/{UNBXD_SITE_KEY}/search'
AVAILABILITY_STATES = ['In Stock', 'Out of Stock', 'Pre-Order', 'Sold Out', 'Coming Soon', 'Discontinued']
MAX_DESCRIPTION_LENGTH = 2000
SKIP_PATH_SEGMENTS = ['/about/', '/contact/', '/faq/', '/help/', '/blog/', '/account/', '/cart/', '/checkout/', '/learn/', '/coin-knowledge']

products_scraped = 0
scraped_urls: set[str] = set()


def parse_price(price_str: str) -> float | None:
    """Extract numeric price from a string like '$5,120.96'."""
    if not price_str:
        return None
    match = re.search(r'\$?([\d,]+\.?\d*)', price_str)
    if match:
        try:
            return float(match.group(1).replace(',', ''))
        except ValueError:
            return None
    return None


def validate_url(url: str) -> bool:
    """Validate that a URL is well-formed and belongs to apmex.com."""
    try:
        parsed = urlparse(url)
        host = parsed.hostname or ''
        return parsed.scheme in ('http', 'https') and host in APMEX_HOSTS
    except Exception:
        return False


def is_search_url(url: str) -> bool:
    """Determine if a URL is a search results page."""
    return '/search' in url and 'q=' in url


def is_category_url(url: str) -> bool:
    """Determine if a URL is a category/listing page."""
    if is_search_url(url):
        return False
    parsed = urlparse(url)
    path = parsed.path.lower().strip('/')
    if not path:
        return True  # Homepage
    # APMEX categories: /category/{id}/{slug}
    if path.startswith('category/'):
        return True
    return False


def is_product_url(url: str) -> bool:
    """Check if a URL looks like a product page."""
    if not validate_url(url):
        return False
    if is_search_url(url):
        return False
    if any(skip in url for skip in SKIP_PATH_SEGMENTS):
        return False
    parsed = urlparse(url)
    path = parsed.path.strip('/')
    if not path:
        return False
    if '.' in path.rsplit('/', 1)[-1]:
        return False
    # APMEX products: /product/{id}/{slug}
    if path.startswith('product/'):
        return True
    return False


def search_unbxd(http: Session, query: str, proxies: dict, rows: int = 48, start: int = 0) -> list[dict]:
    """Query the Unbxd search API directly to get APMEX search results."""
    params = {
        'q': query,
        'version': 'V2',
        'rows': str(rows),
        'start': str(start),
    }
    try:
        resp = http.get(UNBXD_SEARCH_URL, params=params, proxies=proxies, timeout=30)
        if resp.status_code != 200:
            Actor.log.warning(f"Unbxd API returned {resp.status_code}")
            return []
        data = resp.json()
    except Exception as e:
        Actor.log.error(f"Unbxd API request failed: {e}")
        return []

    total = data.get('response', {}).get('numberOfProducts', 0)
    raw_products = data.get('response', {}).get('products', [])
    Actor.log.info(f"Unbxd API: {total} total results, got {len(raw_products)} in this batch (start={start})")

    products = []
    for p in raw_products:
        pid = p.get('uniqueId', '') or p.get('productId', '')
        title = p.get('title', '') or p.get('productName', '')
        slug = re.sub(r'[^a-z0-9]+', '-', title.lower()).strip('-') if title else pid
        url = f"https://www.apmex.com/product/{pid}/{slug}" if pid else None

        # Try to get product URL from the data directly
        product_url = p.get('productUrl', '') or p.get('url', '')
        if product_url:
            if not product_url.startswith('http'):
                if not product_url.startswith('/'):
                    product_url = f"/{product_url}"
                product_url = f"https://www.apmex.com{product_url}"
            url = product_url

        price_val = p.get('price', None) or p.get('sortPrice', None)
        price_text = f"${price_val:,.2f}" if price_val else None

        image = p.get('imageUrl', '') or p.get('image_url', '') or p.get('productImage', '')
        if isinstance(image, list):
            image = image[0] if image else ''
        if image and not image.startswith('http'):
            image = f"https://www.apmex.com{image}"

        # SKU from uniqueId or product URL
        sku = str(pid) if pid else None

        # Description from Unbxd data
        description = p.get('productDescription', '') or p.get('description', '')
        if isinstance(description, list):
            description = description[0] if description else ''
        if description:
            description = description[:MAX_DESCRIPTION_LENGTH]

        # Availability
        availability = 'In Stock'
        avail_val = p.get('availability', '') or p.get('inStock', '')
        if isinstance(avail_val, bool):
            availability = 'In Stock' if avail_val else 'Out of Stock'
        elif isinstance(avail_val, str) and avail_val:
            if 'out' in avail_val.lower():
                availability = 'Out of Stock'

        if url and title:
            products.append({
                'url': url,
                'name': title,
                'price': price_text,
                'priceNumeric': float(price_val) if price_val else None,
                'image': image or None,
                'sku': sku,
                'description': description or None,
                'availability': availability,
            })

    return products


def extract_listing_products(html: str, base_url: str) -> list[dict]:
    """Extract products from an APMEX listing/search page HTML."""
    soup = BeautifulSoup(html, 'html.parser')
    products = []
    seen = set()

    # Strategy 1: APMEX product card selectors
    # Look for product links with /product/ in href
    for item in soup.select('[class*="product"], [class*="item"], [class*="result"], [data-product-id]'):
        link_el = item.select_one('a[href*="/product/"]')
        if not link_el:
            continue

        url = urljoin(base_url, link_el.get('href', ''))
        if url in seen:
            continue
        seen.add(url)

        # Try various name selectors
        name_el = item.select_one(
            'h2, h3, h4, [class*="title"], [class*="name"], '
            '[class*="description"], a[href*="/product/"]'
        )
        name = ''
        if name_el:
            name = name_el.get_text(strip=True)
        if not name:
            name = link_el.get('title', '') or link_el.get_text(strip=True)

        price_el = item.select_one('[class*="price"]')
        price = price_el.get_text(strip=True) if price_el else None

        img_el = item.select_one('img[src], img[data-src]')
        image = None
        if img_el:
            image = img_el.get('src') or img_el.get('data-src')

        if name and len(name) > 3:
            products.append({'url': url, 'name': name, 'price': price, 'image': image})

    # Strategy 2: Find all /product/ links with nearby price text
    if not products:
        for link in soup.select('a[href*="/product/"]'):
            url = urljoin(base_url, link.get('href', ''))
            if url in seen:
                continue
            name = link.get_text(strip=True) or link.get('title', '')
            if not name or len(name) < 4:
                continue
            seen.add(url)

            parent = link.find_parent(['div', 'li', 'article', 'section'])
            price_el = parent.select_one('[class*="price"]') if parent else None
            price = price_el.get_text(strip=True) if price_el else None

            img_el = parent.select_one('img[src]') if parent else None
            image = img_el.get('src') if img_el else None

            products.append({'url': url, 'name': name, 'price': price, 'image': image})

    return products


def extract_product_details(html: str) -> dict:
    """Extract product details from an APMEX product page HTML."""
    soup = BeautifulSoup(html, 'html.parser')

    # Name
    h1 = soup.select_one('h1')
    name = h1.get_text(strip=True) if h1 else None

    # Price — try multiple selectors
    price_el = soup.select_one(
        '[class*="price"] [class*="current"], [class*="price"] [class*="now"], '
        '[class*="product-price"], [itemprop="price"], '
        '[class*="price"]:not([class*="was"]):not([class*="compare"])'
    )
    price_text = price_el.get_text(strip=True) if price_el else None
    # If we got a price container with multiple prices, try to get the specific one
    if price_text and price_text.count('$') > 1:
        # Multiple prices found, try meta tag
        meta_price = soup.select_one('meta[itemprop="price"], meta[property="product:price:amount"]')
        if meta_price:
            amount = meta_price.get('content', '')
            if amount:
                price_text = f"${amount}"

    # Image — og:image first, then product gallery
    og_image = soup.select_one('meta[property="og:image"]')
    image_url = og_image.get('content') if og_image else None
    if not image_url:
        img_el = soup.select_one(
            '[class*="product"] img[src*="apmex"], '
            '[class*="gallery"] img, [class*="main-image"] img, '
            'img[itemprop="image"]'
        )
        image_url = img_el.get('src') if img_el else None

    # SKU — from product ID in URL or page metadata
    sku = None
    sku_el = soup.select_one('[itemprop="sku"], [class*="sku"], [class*="product-id"]')
    if sku_el:
        sku = sku_el.get_text(strip=True) or sku_el.get('content', '')
    if not sku:
        meta_sku = soup.select_one('meta[itemprop="sku"], meta[property="product:retailer_item_id"]')
        if meta_sku:
            sku = meta_sku.get('content')

    # Availability
    availability = "Unknown"
    avail_el = soup.select_one('[itemprop="availability"]')
    if avail_el:
        avail_text = avail_el.get('content', '') or avail_el.get('href', '') or avail_el.get_text()
        if 'InStock' in avail_text or 'instock' in avail_text.lower():
            availability = "In Stock"
        elif 'OutOfStock' in avail_text or 'outofstock' in avail_text.lower():
            availability = "Out of Stock"
        elif 'PreOrder' in avail_text or 'preorder' in avail_text.lower():
            availability = "Pre-Order"
    if availability == "Unknown":
        page_text = soup.get_text()
        for state in AVAILABILITY_STATES:
            if state in page_text:
                availability = state
                break

    # Description
    desc_el = soup.select_one(
        '[itemprop="description"], [class*="product-description"], '
        '[class*="description"] [class*="value"], #description'
    )
    description = desc_el.get_text(strip=True)[:MAX_DESCRIPTION_LENGTH] if desc_el else None

    return {
        'name': name,
        'price': price_text if price_text and '$' in str(price_text) else None,
        'priceNumeric': parse_price(price_text) if price_text else None,
        'imageUrl': image_url,
        'sku': sku,
        'availability': availability,
        'description': description,
    }


def get_next_page_url(html: str, base_url: str) -> str | None:
    """Get the next page URL from pagination."""
    soup = BeautifulSoup(html, 'html.parser')
    next_link = soup.select_one(
        'a[rel="next"], a.next, [class*="pagination"] a[class*="next"], '
        '[class*="pager"] a[class*="next"]'
    )
    if next_link:
        return urljoin(base_url, next_link.get('href', ''))
    return None


def init_session(proxies: dict) -> Session:
    """Create an HTTP session with Chrome TLS impersonation and warm it up
    by visiting the homepage to establish WAF cookies."""
    http = Session(impersonate="chrome110")

    # Visit homepage to get WAF session cookies (required before other pages)
    home_resp = http.get("https://www.apmex.com/", proxies=proxies, timeout=30)
    Actor.log.info(f"Homepage warm-up: status={home_resp.status_code}, length={len(home_resp.text)}, cookies={len(http.cookies)}")

    if home_resp.status_code != 200:
        Actor.log.warning(f"Homepage returned {home_resp.status_code}, scraping may fail")
        Actor.log.info(f"Homepage body preview: {home_resp.text[:500]}")

    # Set Referer for all subsequent requests (WAF checks this)
    http.headers.update({'Referer': 'https://www.apmex.com/'})

    return http


async def scrape_search(http: Session, query: str, proxies: dict, max_items: int) -> None:
    """Scrape search results using the Unbxd API."""
    global products_scraped
    start = 0
    rows = min(48, max_items - products_scraped)

    while products_scraped < max_items:
        products = search_unbxd(http, query, proxies, rows=rows, start=start)
        if not products:
            break

        for product in products:
            if products_scraped >= max_items:
                break

            prod_url = product['url'].rstrip('/')
            if prod_url in scraped_urls:
                continue
            scraped_urls.add(prod_url)

            # Fetch the full product page for detailed data
            try:
                prod_resp = http.get(prod_url, proxies=proxies, timeout=30)
                if prod_resp.status_code == 200:
                    details = extract_product_details(prod_resp.text)
                    await Actor.push_data({
                        'url': prod_url,
                        'name': details['name'] or product.get('name', ''),
                        'price': details['price'] or product.get('price'),
                        'priceNumeric': details['priceNumeric'] or product.get('priceNumeric'),
                        'imageUrl': details['imageUrl'] or product.get('image'),
                        'sku': details['sku'],
                        'availability': details['availability'],
                        'description': details['description'],
                        'scrapedAt': datetime.now(timezone.utc).isoformat(),
                    })
                else:
                    Actor.log.warning(f"Product page {prod_url} returned {prod_resp.status_code}, using API data")
                    await Actor.push_data({
                        'url': prod_url,
                        'name': product.get('name', ''),
                        'price': product.get('price'),
                        'priceNumeric': product.get('priceNumeric'),
                        'imageUrl': product.get('image'),
                        'sku': product.get('sku'),
                        'availability': product.get('availability', 'In Stock'),
                        'description': product.get('description'),
                        'scrapedAt': datetime.now(timezone.utc).isoformat(),
                    })
            except Exception as e:
                Actor.log.warning(f"Failed to fetch product {prod_url}: {e}, using API data")
                await Actor.push_data({
                    'url': prod_url,
                    'name': product.get('name', ''),
                    'price': product.get('price'),
                    'priceNumeric': product.get('priceNumeric'),
                    'imageUrl': product.get('image'),
                    'sku': product.get('sku'),
                    'availability': product.get('availability', 'In Stock'),
                    'description': product.get('description'),
                    'scrapedAt': datetime.now(timezone.utc).isoformat(),
                })

            products_scraped += 1
            Actor.log.info(f"Scraped {products_scraped}/{max_items} products")

        start += len(products)
        rows = min(48, max_items - products_scraped)


async def scrape_listing(http: Session, url: str, proxies: dict, max_items: int) -> None:
    """Scrape a category listing page and follow pagination."""
    global products_scraped

    page_num = 1
    current_url = url

    while current_url and products_scraped < max_items:
        Actor.log.info(f"Fetching listing page {page_num}: {current_url}")

        try:
            response = http.get(current_url, proxies=proxies, timeout=30)
        except Exception as e:
            Actor.log.error(f"Failed to fetch listing {current_url}: {e}")
            break

        if response.status_code != 200:
            Actor.log.warning(f"Non-200 status ({response.status_code}) for listing {current_url}")
            break

        products = extract_listing_products(response.text, current_url)
        Actor.log.info(f"Found {len(products)} products on listing page {page_num}")

        for product in products:
            if products_scraped >= max_items:
                break

            prod_url = product['url'].rstrip('/')
            if not is_product_url(prod_url):
                continue
            if prod_url in scraped_urls:
                continue
            scraped_urls.add(prod_url)

            try:
                prod_resp = http.get(prod_url, proxies=proxies, timeout=30)
                if prod_resp.status_code == 200:
                    details = extract_product_details(prod_resp.text)
                    await Actor.push_data({
                        'url': prod_url,
                        'name': details['name'] or product.get('name', ''),
                        'price': details['price'] or product.get('price'),
                        'priceNumeric': details['priceNumeric'] or parse_price(product.get('price')),
                        'imageUrl': details['imageUrl'] or product.get('image'),
                        'sku': details['sku'],
                        'availability': details['availability'],
                        'description': details['description'],
                        'scrapedAt': datetime.now(timezone.utc).isoformat(),
                    })
                else:
                    Actor.log.warning(f"Product page {prod_url} returned {prod_resp.status_code}, using listing data")
                    await Actor.push_data({
                        'url': prod_url,
                        'name': product.get('name', ''),
                        'price': product.get('price'),
                        'priceNumeric': parse_price(product.get('price')),
                        'imageUrl': product.get('image'),
                        'sku': None,
                        'availability': None,
                        'description': None,
                        'scrapedAt': datetime.now(timezone.utc).isoformat(),
                    })
            except Exception as e:
                Actor.log.warning(f"Failed to fetch product {prod_url}: {e}")

            products_scraped += 1
            Actor.log.info(f"Scraped {products_scraped}/{max_items} products")

        next_url = get_next_page_url(response.text, current_url)
        if next_url and next_url != current_url:
            current_url = next_url
            page_num += 1
        else:
            break


async def scrape_product(http: Session, url: str, proxies: dict, max_items: int) -> None:
    """Scrape a single product page."""
    global products_scraped
    if products_scraped >= max_items:
        return

    url = url.rstrip('/')
    if url in scraped_urls:
        return
    scraped_urls.add(url)

    Actor.log.info(f"Fetching product ({products_scraped + 1}/{max_items}): {url}")

    try:
        response = http.get(url, proxies=proxies, timeout=30)
    except Exception as e:
        Actor.log.error(f"Failed to fetch product {url}: {e}")
        return

    if response.status_code != 200:
        Actor.log.warning(f"Non-200 status ({response.status_code}) for product {url}")
        return

    details = extract_product_details(response.text)

    await Actor.push_data({
        'url': url,
        'name': details['name'],
        'price': details['price'],
        'priceNumeric': details['priceNumeric'],
        'imageUrl': details['imageUrl'],
        'sku': details['sku'],
        'availability': details['availability'],
        'description': details['description'],
        'scrapedAt': datetime.now(timezone.utc).isoformat(),
    })

    products_scraped += 1
    Actor.log.info(f"Scraped {products_scraped}/{max_items} products")


async def main():
    global products_scraped

    async with Actor:
        actor_input = await Actor.get_input() or {}
        start_urls_input = actor_input.get("start_urls", [])
        search_terms = actor_input.get("search_terms", [])
        max_items = actor_input.get("max_items", 10)

        # Build URLs from search terms (search terms use Unbxd API directly)
        search_queries = []
        start_urls = []
        for term in search_terms:
            term = term.strip()
            if term:
                search_queries.append(term)
                Actor.log.info(f"Added search term: '{term}' (will use Unbxd API)")

        # Add explicit start URLs
        for item in start_urls_input:
            if isinstance(item, dict) and "url" in item:
                url = item["url"]
            elif isinstance(item, str):
                url = item
            else:
                Actor.log.warning(f"Skipping invalid start_urls entry: {item}")
                continue
            if validate_url(url):
                start_urls.append(url)
            else:
                Actor.log.warning(f"Skipping non-APMEX URL: {url}")

        if not search_queries and not start_urls:
            default_term = "Silver coin"
            search_queries = [default_term]
            Actor.log.info(f"No input provided, defaulting to search: '{default_term}'")

        Actor.log.info(f"Starting APMEX Scraper with {len(search_queries)} search queries, {len(start_urls)} start URLs, max_items={max_items}")

        # Set up proxy — APMEX requires US residential proxies (Cloudflare WAF).
        Actor.log.info("Configuring RESIDENTIAL proxy with US country (required for APMEX)")
        proxy_configuration = await Actor.create_proxy_configuration(
            actor_proxy_input={
                'useApifyProxy': True,
                'apifyProxyGroups': ['RESIDENTIAL'],
                'apifyProxyCountry': 'US',
            },
        )

        proxy_url = await proxy_configuration.new_url()
        proxies = {"http": proxy_url, "https": proxy_url}

        # Initialize HTTP session with Chrome TLS impersonation + homepage warm-up
        http = init_session(proxies)

        # Process search queries via Unbxd API
        for query in search_queries:
            if products_scraped >= max_items:
                break
            Actor.log.info(f"Using Unbxd API for search query: '{query}'")
            await scrape_search(http, query, proxies, max_items)

        # Process start URLs (category and product pages)
        for url in start_urls:
            if products_scraped >= max_items:
                break

            if is_search_url(url):
                parsed = urlparse(url)
                qs = parse_qs(parsed.query)
                query = qs.get('q', [''])[0]
                if query:
                    Actor.log.info(f"Using Unbxd API for search URL query: '{query}'")
                    await scrape_search(http, query, proxies, max_items)
            elif is_category_url(url):
                await scrape_listing(http, url, proxies, max_items)
            elif is_product_url(url):
                await scrape_product(http, url, proxies, max_items)
            else:
                Actor.log.warning(f"Could not classify URL, trying as listing: {url}")
                await scrape_listing(http, url, proxies, max_items)

        Actor.log.info(f'Scraping completed. Total products scraped: {products_scraped}')


if __name__ == "__main__":
    asyncio.run(main())
