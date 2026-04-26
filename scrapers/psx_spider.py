"""
psx_spider.py
-------------
Scrapy spider that scrapes https://dps.psx.com.pk/indices
and extracts per-symbol current prices.

PSX renders its data via JavaScript (React/Angular SPA).
Strategy:
  1. First attempt: parse JSON embedded in <script> tags (fastest).
  2. Fallback: use Playwright (scrapy-playwright) to render JS and
     scrape the live DOM table.

Run standalone:
    python scrapers/psx_spider.py
"""

import json
import re
import logging
from datetime import datetime, timezone

import scrapy
from scrapy.http import Response

logger = logging.getLogger(__name__)


# --- Helpers ------------------------------------------------------------------

def _clean_price(raw: str) -> float | None:
    try:
        return float(raw.replace(",", "").strip())
    except (ValueError, AttributeError):
        return None


def _parse_change_pct(raw: str) -> float | None:
    try:
        return float(raw.replace("%", "").replace("+", "").strip())
    except (ValueError, AttributeError):
        return None


# --- Spider -------------------------------------------------------------------

class PsxIndicesSpider(scrapy.Spider):
    name = "psx_indices"
    allowed_domains = ["dps.psx.com.pk"]
    start_urls = ["https://dps.psx.com.pk/indices"]

    custom_settings = {
        "DOWNLOAD_DELAY": 2,
        "RANDOMIZE_DOWNLOAD_DELAY": True,
        "CONCURRENT_REQUESTS": 1,
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0 Safari/537.36"
        ),
        "DOWNLOAD_HANDLERS": {
            "https": "scrapy_playwright.handler.ScrapyPlaywrightDownloadHandler",
        },
        "TWISTED_REACTOR": "twisted.internet.asyncioreactor.AsyncioSelectorReactor",
        "PLAYWRIGHT_LAUNCH_OPTIONS": {"headless": True},
        "PLAYWRIGHT_DEFAULT_NAVIGATION_TIMEOUT": 30_000,
        "COOKIES_ENABLED": False,
        "LOG_LEVEL": "WARNING",
    }

    # -------------------------------------------------------------------------
    # start_requests — plain sync, no async, no Generator type hint
    # -------------------------------------------------------------------------

    def start_requests(self):
        for url in self.start_urls:
            yield scrapy.Request(
                url,
                callback=self.parse,
                errback=self.errback,
                meta={"playwright": False},
            )

    # -------------------------------------------------------------------------
    # parse — plain sync callback (yield is fine here, not async)
    # -------------------------------------------------------------------------

    def parse(self, response: Response):
        logger.debug("Parsing PSX page (static): %s", response.url)

        prices = self._try_parse_json_script(response)
        if prices:
            logger.info("Parsed %d symbols from embedded JSON", len(prices))
            for item in prices:
                yield item
            return

        prices = self._try_parse_html_table(response)
        if prices:
            logger.info("Parsed %d symbols from HTML table", len(prices))
            for item in prices:
                yield item
            return

        # Fallback: re-request with Playwright
        logger.warning("Static parse yielded no results — retrying with Playwright")
        yield scrapy.Request(
            response.url,
            callback=self.parse_playwright,
            meta={
                "playwright": True,
                "playwright_include_page": True,
                "playwright_page_methods": [
                    {
                        "method": "wait_for_selector",
                        "args": ["table, .stock-row, [class*='ticker']"],
                        "kwargs": {"timeout": 20_000},
                    }
                ],
            },
            dont_filter=True,
        )

    # -------------------------------------------------------------------------
    # parse_playwright — async def is required by scrapy-playwright,
    # but we must use plain `yield`, NOT `yield from`
    # -------------------------------------------------------------------------

    async def parse_playwright(self, response: Response):
        page = response.meta.get("playwright_page")
        if page:
            await page.close()

        prices = self._try_parse_html_table(response)
        if prices:
            logger.info("Playwright: parsed %d symbols", len(prices))
            for item in prices:       # yield one at a time — no yield from in async
                yield item
        else:
            logger.error("Could not extract any stock prices from %s", response.url)

    # -------------------------------------------------------------------------
    # Internal parsers — return plain lists, never yield themselves
    # -------------------------------------------------------------------------

    def _try_parse_json_script(self, response: Response) -> list[dict]:
        results = []
        for script in response.css("script::text").getall():
            for match in re.finditer(
                r'\{[^{}]*"symbol"\s*:\s*"([A-Z0-9]+)"[^{}]*\}', script
            ):
                try:
                    obj = json.loads(match.group(0))
                    price = (
                        obj.get("current")
                        or obj.get("ldcp")
                        or obj.get("close")
                        or obj.get("price")
                    )
                    if price is None:
                        continue
                    results.append(self._build_item(
                        symbol=obj["symbol"],
                        current_price=float(price),
                        change_pct=obj.get("change_p") or obj.get("pct"),
                        open_price=obj.get("open"),
                        high=obj.get("high"),
                        low=obj.get("low"),
                        volume=obj.get("volume"),
                    ))
                except (json.JSONDecodeError, KeyError, ValueError):
                    continue
        return results

    def _try_parse_html_table(self, response: Response) -> list[dict]:
        results = []

        # Strategy: <table> rows
        for row in response.css("table tbody tr"):
            cells = [c.strip() for c in row.css("td::text").getall() if c.strip()]
            if len(cells) < 2:
                continue
            symbol = cells[0].upper()
            price = None
            for cell in cells[1:]:
                p = _clean_price(cell)
                if p and p > 0.5:
                    price = p
                    break
            if symbol and price:
                results.append(self._build_item(symbol=symbol, current_price=price))

        if results:
            return results

        # Strategy: generic div rows
        for row in response.css("[class*='row'], [class*='stock'], [class*='ticker']"):
            symbol_el = row.css("[class*='symbol']::text, [class*='ticker']::text").get()
            price_el  = row.css("[class*='price']::text, [class*='current']::text").get()
            if symbol_el and price_el:
                price = _clean_price(price_el)
                if price:
                    results.append(self._build_item(
                        symbol=symbol_el.strip().upper(),
                        current_price=price,
                    ))

        return results

    @staticmethod
    def _build_item(
        symbol: str,
        current_price: float,
        change_pct=None,
        open_price=None,
        high=None,
        low=None,
        volume=None,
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

    def errback(self, failure):
        logger.error("Request failed: %s", failure.value)


# --- Standalone runner --------------------------------------------------------

def run_spider_sync() -> list[dict]:
    """
    Run the spider in a child process and return collected items.
    Child process is required because Twisted's reactor cannot be restarted.
    """
    import multiprocessing
    from scrapy.crawler import CrawlerProcess

    def _run(queue: multiprocessing.Queue):
        collected: list[dict] = []

        class _CollectPipeline:
            def process_item(self, item, spider):
                collected.append(item)
                return item

        process = CrawlerProcess(settings={
            "ITEM_PIPELINES": {"__main__._CollectPipeline": 100},
            "LOG_ENABLED": False,
        })
        process.crawl(PsxIndicesSpider)
        process.start()
        queue.put(collected)

    q: multiprocessing.Queue = multiprocessing.Queue()
    p = multiprocessing.Process(target=_run, args=(q,))
    p.start()
    p.join(timeout=120)
    return q.get() if not q.empty() else []


if __name__ == "__main__":
    import pprint
    pprint.pprint(run_spider_sync())
