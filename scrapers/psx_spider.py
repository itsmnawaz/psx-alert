"""
psx_spider.py
─────────────
Scrapy spider that scrapes https://dps.psx.com.pk/indices
and extracts per-symbol current prices.

PSX renders its data via JavaScript (React/Angular SPA).
Strategy:
  1. First attempt: parse JSON embedded in <script> tags (fastest).
  2. Fallback: use Playwright (scrapy-playwright) to render JS and
     scrape the live DOM table.

Run standalone:
    python scrapers/psx_spider.py

Or via Scrapy CLI:
    scrapy crawl psx_indices -o prices.json
"""

import json
import re
import logging
from datetime import datetime, timezone
from typing import Generator

import scrapy
from scrapy import signals
from scrapy.http import Response

logger = logging.getLogger(__name__)

# ─── Helpers ──────────────────────────────────────────────────────────────────

def _clean_price(raw: str) -> float | None:
    """Strip commas/spaces and cast to float; return None on failure."""
    try:
        return float(raw.replace(",", "").strip())
    except (ValueError, AttributeError):
        return None


def _parse_change_pct(raw: str) -> float | None:
    """Parse change-percentage strings like '-2.34%' or '+1.05'."""
    try:
        return float(raw.replace("%", "").replace("+", "").strip())
    except (ValueError, AttributeError):
        return None


# ─── Spider ───────────────────────────────────────────────────────────────────

class PsxIndicesSpider(scrapy.Spider):
    name = "psx_indices"
    allowed_domains = ["dps.psx.com.pk"]
    start_urls = ["https://dps.psx.com.pk/indices"]

    custom_settings = {
        # Polite crawling — PSX is a public site, respect it
        "DOWNLOAD_DELAY": 2,
        "RANDOMIZE_DOWNLOAD_DELAY": True,
        "CONCURRENT_REQUESTS": 1,
        # Rotate UA so we don't get blocked
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0 Safari/537.36"
        ),
        # Enable Playwright for JS rendering (fallback path)
        # Requires: pip install scrapy-playwright && playwright install chromium
        "DOWNLOAD_HANDLERS": {
            "https": "scrapy_playwright.handler.ScrapyPlaywrightDownloadHandler",
        },
        "TWISTED_REACTOR": "twisted.internet.asyncioreactor.AsyncioSelectorReactor",
        "PLAYWRIGHT_LAUNCH_OPTIONS": {"headless": True},
        "PLAYWRIGHT_DEFAULT_NAVIGATION_TIMEOUT": 30_000,
        # Feed
        "FEEDS": {},  # Controlled externally via the pipeline
        "LOG_LEVEL": "WARNING",
    }

    # ------------------------------------------------------------------
    # Request
    # ------------------------------------------------------------------

    def start_requests(self) -> Generator:
        for url in self.start_urls:
            yield scrapy.Request(
                url,
                callback=self.parse,
                meta={
                    # Try static parse first; Playwright kicks in only on retry
                    "playwright": False,
                },
                errback=self.errback,
            )

    # ------------------------------------------------------------------
    # Parse — static path
    # ------------------------------------------------------------------

    def parse(self, response: Response):  # noqa: D102
        logger.debug("Parsing PSX page (static): %s", response.url)

        # ── Strategy 1: embedded JSON in <script> tags ─────────────────
        prices = self._try_parse_json_script(response)
        if prices:
            logger.info("Parsed %d symbols from embedded JSON", len(prices))
            yield from prices
            return

        # ── Strategy 2: HTML table rows ────────────────────────────────
        prices = self._try_parse_html_table(response)
        if prices:
            logger.info("Parsed %d symbols from HTML table", len(prices))
            yield from prices
            return

        # ── Fallback: re-request with Playwright ───────────────────────
        logger.warning(
            "Static parse yielded no results — retrying with Playwright"
        )
        yield scrapy.Request(
            response.url,
            callback=self.parse_playwright,
            meta={
                "playwright": True,
                "playwright_include_page": True,
                "playwright_page_methods": [
                    # Wait for any table/grid that holds stock rows
                    {
                        "method": "wait_for_selector",
                        "args": ["table, .stock-row, [class*='ticker']"],
                        "kwargs": {"timeout": 20_000},
                    }
                ],
            },
            dont_filter=True,
        )

    # ------------------------------------------------------------------
    # Parse — Playwright (JS-rendered) path
    # ------------------------------------------------------------------

    async def parse_playwright(self, response: Response):
        """Fallback parser that runs after Playwright has rendered the page."""
        page = response.meta.get("playwright_page")
        if page:
            await page.close()

        prices = self._try_parse_html_table(response)
        if prices:
            logger.info(
                "Playwright: parsed %d symbols from rendered DOM", len(prices)
            )
            yield from prices
        else:
            logger.error(
                "Could not extract any stock prices from %s", response.url
            )

    # ------------------------------------------------------------------
    # Internal parsers
    # ------------------------------------------------------------------

    def _try_parse_json_script(self, response: Response) -> list[dict]:
        """
        PSX sometimes embeds window.__INITIAL_STATE__ or similar JSON blobs.
        We try several known patterns.
        """
        results = []
        script_texts = response.css("script::text").getall()

        for script in script_texts:
            # Pattern: {"symbol":"OGDC","current":185.5,"change":-2.1,...}
            matches = re.findall(
                r'\{[^{}]*"symbol"\s*:\s*"([A-Z0-9]+)"[^{}]*\}', script
            )
            if not matches:
                continue

            for match in re.finditer(
                r'\{[^{}]*"symbol"\s*:\s*"([A-Z0-9]+)"[^{}]*\}', script
            ):
                try:
                    obj = json.loads(match.group(0))
                    price = (
                        obj.get("current")
                        or obj.get("ldcp")       # last day closing price
                        or obj.get("close")
                        or obj.get("price")
                    )
                    if price is None:
                        continue
                    results.append(
                        self._build_item(
                            symbol=obj["symbol"],
                            current_price=float(price),
                            change_pct=obj.get("change_p") or obj.get("pct"),
                            open_price=obj.get("open"),
                            high=obj.get("high"),
                            low=obj.get("low"),
                            volume=obj.get("volume"),
                        )
                    )
                except (json.JSONDecodeError, KeyError, ValueError):
                    continue

        return results

    def _try_parse_html_table(self, response: Response) -> list[dict]:
        """
        Parse standard HTML <table> rows.
        PSX tables typically have columns:
          Symbol | LDCP | Open | High | Low | Current | Change | Change% | Volume
        We try multiple selector strategies.
        """
        results = []

        # ── Try <table> rows first ──────────────────────────────────────
        rows = response.css("table tbody tr")
        if rows:
            for row in rows:
                cells = [c.strip() for c in row.css("td::text").getall() if c.strip()]
                if len(cells) < 2:
                    continue
                symbol = cells[0].upper()
                # Heuristic: find the first cell that looks like a price
                price = None
                for cell in cells[1:]:
                    p = _clean_price(cell)
                    if p and p > 0.5:  # filter out tiny change% values
                        price = p
                        break
                if symbol and price:
                    results.append(
                        self._build_item(
                            symbol=symbol,
                            current_price=price,
                        )
                    )
            if results:
                return results

        # ── Try generic row divs ───────────────────────────────────────
        for row in response.css("[class*='row'], [class*='stock'], [class*='ticker']"):
            symbol_el = row.css("[class*='symbol']::text, [class*='ticker']::text").get()
            price_el = row.css("[class*='price']::text, [class*='current']::text").get()
            if symbol_el and price_el:
                price = _clean_price(price_el)
                if price:
                    results.append(
                        self._build_item(
                            symbol=symbol_el.strip().upper(),
                            current_price=price,
                        )
                    )

        return results

    # ------------------------------------------------------------------
    # Item builder
    # ------------------------------------------------------------------

    @staticmethod
    def _build_item(
        symbol: str,
        current_price: float,
        change_pct: float | None = None,
        open_price: float | None = None,
        high: float | None = None,
        low: float | None = None,
        volume: int | None = None,
    ) -> dict:
        return {
            "symbol": symbol,
            "current_price": current_price,
            "change_pct": _parse_change_pct(str(change_pct)) if change_pct else None,
            "open_price": _clean_price(str(open_price)) if open_price else None,
            "high": _clean_price(str(high)) if high else None,
            "low": _clean_price(str(low)) if low else None,
            "volume": int(volume) if volume else None,
            "scraped_at": datetime.now(timezone.utc).isoformat(),
        }

    # ------------------------------------------------------------------
    # Error handler
    # ------------------------------------------------------------------

    def errback(self, failure):
        logger.error("Request failed: %s", failure.value)


# ─── Standalone runner ────────────────────────────────────────────────────────

def run_spider_sync() -> list[dict]:
    """
    Run the spider synchronously and return collected items.
    Used by the scheduler/FastAPI to get fresh prices in-process.
    """
    from scrapy.crawler import CrawlerProcess
    from scrapy.utils.project import get_project_settings
    import multiprocessing

    items: list[dict] = []

    def _run(queue: multiprocessing.Queue):
        """Inner function that runs in a child process (avoids reactor restart)."""
        collected: list[dict] = []

        class _CollectPipeline:
            def process_item(self, item, spider):  # noqa: D102
                collected.append(item)
                return item

        settings = get_project_settings()
        settings.update(
            {
                "ITEM_PIPELINES": {
                    "__main__._CollectPipeline": 100,
                },
                "LOG_ENABLED": False,
            }
        )
        process = CrawlerProcess(settings)
        process.crawl(PsxIndicesSpider)
        process.start()
        queue.put(collected)

    q: multiprocessing.Queue = multiprocessing.Queue()
    p = multiprocessing.Process(target=_run, args=(q,))
    p.start()
    p.join(timeout=120)
    if not q.empty():
        items = q.get()
    return items


if __name__ == "__main__":
    import pprint
    results = run_spider_sync()
    pprint.pprint(results)
