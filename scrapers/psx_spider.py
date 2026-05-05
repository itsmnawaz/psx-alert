"""
psx_spider.py
-------------
Scrapy spider that scrapes the PSX company page:
    GET https://dps.psx.com.pk/company/{SYMBOL}

The page is server-rendered HTML — no JavaScript execution needed.
Price data is extracted directly from CSS selectors.

Key selectors (from actual PSX HTML):
    Current Price : div.quote__close          e.g. "Rs.311.42"
    Open          : div.stats_item nth(0) > div.stats_value
    High          : div.stats_item nth(1) > div.stats_value
    Low           : div.stats_item nth(2) > div.stats_value
    Volume        : div.stats_item nth(3) > div.stats_value
    LDCP          : stats section row 3, item 0
"""

import re
import logging
import subprocess
import json
from datetime import datetime, timezone

import scrapy
from scrapy.http import Response

logger = logging.getLogger(__name__)

BASE_URL = "https://dps.psx.com.pk/company/{symbol}"


def _to_float(text: str) -> float | None:
    """Strip Rs., commas, spaces and cast to float."""
    if not text:
        return None
    try:
        # Remove "Rs." prefix first, then strip everything except digits and dot
        cleaned = text.strip()
        cleaned = re.sub(r"^Rs\.", "", cleaned)        # remove leading "Rs."
        cleaned = re.sub(r"[^\d.]", "", cleaned)       # remove commas, spaces etc
        return float(cleaned) if cleaned else None
    except ValueError:
        return None


class PsxCompanySpider(scrapy.Spider):
    name = "psx_company"
    allowed_domains = ["dps.psx.com.pk"]

    # symbols injected at runtime by run_spider_sync()
    symbols: list[str] = []

    custom_settings = {
        "DOWNLOAD_DELAY": 1,
        "RANDOMIZE_DOWNLOAD_DELAY": True,
        "CONCURRENT_REQUESTS": 2,
        "USER_AGENT": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0 Safari/537.36"
        ),
        "DEFAULT_REQUEST_HEADERS": {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.5",
        },
        "COOKIES_ENABLED": False,
        "RETRY_TIMES": 2,
        "RETRY_HTTP_CODES": [500, 502, 503, 504, 408, 429],
        "LOG_LEVEL": "WARNING",
    }

    # -------------------------------------------------------------------------
    # start / start_requests — one request per symbol
    # start() is required for Scrapy 2.13+; start_requests() kept for compat
    # -------------------------------------------------------------------------

    async def start(self):
        for symbol in self.symbols:
            yield scrapy.Request(
                BASE_URL.format(symbol=symbol.upper()),
                callback=self.parse,
                errback=self.errback,
                meta={"symbol": symbol.upper()},
            )

    def start_requests(self):
        for symbol in self.symbols:
            yield scrapy.Request(
                BASE_URL.format(symbol=symbol.upper()),
                callback=self.parse,
                errback=self.errback,
                meta={"symbol": symbol.upper()},
            )

    # -------------------------------------------------------------------------
    # parse — extract price data from server-rendered HTML
    # -------------------------------------------------------------------------

    def parse(self, response: Response):
        symbol = response.meta["symbol"]

        # -- Current price --
        # <div class="quote__close">Rs.311.42</div>
        current_raw = response.css("div.quote__close::text").get("")
        current_price = _to_float(current_raw)

        if not current_price:
            # Try alternative selectors and log what we find
            alts = {
                "quote__close":     response.css("div.quote__close::text").getall(),
                "quote__price":     response.css("div.quote__price::text").getall(),
                "quote__close span":response.css(".quote__close span::text").getall(),
                "Rs. text":         response.css("*::text").re(r"Rs\.\d+"),
                "all divs w price": response.css("[class*=quote]::text").getall(),
            }
            logger.warning(
                "%s — could not find current price. Selector probes:\n%s",
                symbol,
                alts,
            )
            # Also log a mid-page HTML chunk where price likely lives
            idx = response.text.find("quote__price")
            if idx >= 0:
                logger.warning(
                    "%s — quote__price HTML context:\n%s",
                    symbol,
                    response.text[idx:idx+500],
                )
            return

        # -- Stats panel: first <div class="stats stats--noborder"> --
        # Contains 4 items: Open, High, Low, Volume
        stat_vals = response.css(
            "div.stats.stats--noborder div.stats_value::text"
        ).getall()

        open_price = _to_float(stat_vals[0]) if len(stat_vals) > 0 else None
        high        = _to_float(stat_vals[1]) if len(stat_vals) > 1 else None
        low         = _to_float(stat_vals[2]) if len(stat_vals) > 2 else None
        volume_raw  = stat_vals[3].replace(",", "") if len(stat_vals) > 3 else None
        volume      = int(float(volume_raw)) if volume_raw else None

        # -- LDCP: last day closing price --
        # Label "LDCP" followed by its value in the next stats block
        ldcp = None
        for item in response.css("div.stats_item"):
            label = item.css("div.stats_label::text").get("").strip()
            if label == "LDCP":
                ldcp = _to_float(item.css("div.stats_value::text").get(""))
                break

        # -- Change % from page --
        change_val = response.css("div.change__value::text").get("").strip()
        change_pct_text = response.css("div.change__percent::text").get("").strip()
        # change__percent looks like "(1.52%)" — extract the number
        change_pct = None
        m = re.search(r"[\d.]+", change_pct_text)
        if m:
            sign = -1 if "change__text--neg" in (
                response.css("div.quote__change").attrib.get("class", "")
            ) else 1
            change_pct = round(sign * float(m.group()), 2)

        yield {
            "symbol": symbol,
            "current_price": current_price,
            "open_price": open_price,
            "high": high,
            "low": low,
            "volume": volume,
            "ldcp": ldcp,
            "change_pct_day": change_pct,  # vs previous close, not vs avg buy
            "scraped_at": datetime.now(timezone.utc).isoformat(),
            "url": response.url,
        }

    # -------------------------------------------------------------------------
    # Error handler
    # -------------------------------------------------------------------------

    def errback(self, failure):
        symbol = failure.request.meta.get("symbol", "UNKNOWN")
        logger.error("Request failed for %s: %s", symbol, failure.value)


# --- Standalone runner --------------------------------------------------------

def run_spider_sync(symbols: list[str]) -> list[dict]:
    """
    Run the spider in a subprocess to avoid Twisted reactor restart issues.
    Symbols are written to a temp file; results are read from another.
    """
    import sys
    import os
    import tempfile

    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        json.dump(symbols, f)
        symbols_file = f.name

    output_file = symbols_file + "_out.json"

    helper_script = """
import json, sys
sys.path.insert(0, {root!r})

from scrapy.crawler import CrawlerProcess
from scrapers.psx_spider import PsxCompanySpider

with open({symbols_file!r}) as f:
    symbols = json.load(f)

collected = []

class _Pipeline:
    def process_item(self, item, spider):
        collected.append(dict(item))
        return item

process = CrawlerProcess(settings={{
    'ITEM_PIPELINES': {{'__main__._Pipeline': 100}},
    'LOG_ENABLED': True,
    'LOG_LEVEL': 'WARNING',
}})
process.crawl(PsxCompanySpider, symbols=symbols)
process.start()

with open({output_file!r}, 'w') as f:
    json.dump(collected, f)
""".format(
        root=project_root,
        symbols_file=symbols_file,
        output_file=output_file,
    )

    try:
        result = subprocess.run(
            [sys.executable, "-c", helper_script],
            timeout=120,
            capture_output=True,
            text=True,
        )

        # Always log stderr so we can see Scrapy warnings/errors
        if result.stderr.strip():
            logger.warning("Spider subprocess stderr:\n%s", result.stderr[-1500:])

        if result.returncode != 0:
            logger.error("Spider subprocess exited with code %s", result.returncode)
            return []

        if result.stdout.strip():
            logger.debug("Spider subprocess stdout: %s", result.stdout[:500])

        if os.path.exists(output_file):
            with open(output_file) as f:
                data = json.load(f)
            logger.info("Spider collected %d items", len(data))
            return data

        logger.error("Output file not found: %s", output_file)
        return []

    except subprocess.TimeoutExpired:
        logger.error("Spider subprocess timed out after 120s")
        return []
    except Exception as exc:
        logger.error("Spider runner error: %s", exc)
        return []
    finally:
        for path in [symbols_file, output_file]:
            try:
                os.unlink(path)
            except OSError:
                pass


if __name__ == "__main__":
    import pprint
    from pathlib import Path

    logging.basicConfig(level=logging.INFO)

    portfolio_file = Path(__file__).parent.parent / "portfolio.json"
    with open(portfolio_file) as f:
        portfolio = json.load(f)

    symbols = [h["symbol"].upper() for h in portfolio.get("portfolio", [])]
    print(f"Fetching prices for {len(symbols)} symbols: {symbols}\n")
    pprint.pprint(run_spider_sync(symbols))