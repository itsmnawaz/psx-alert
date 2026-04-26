# Scrapy settings for PSX Alert project

BOT_NAME = "psx_alert"
SPIDER_MODULES = ["scrapers"]
NEWSPIDER_MODULE = "scrapers"

# Polite crawling
ROBOTSTXT_OBEY = False   # PSX indices page is a dashboard, not standard crawl target
DOWNLOAD_DELAY = 2
RANDOMIZE_DOWNLOAD_DELAY = True
CONCURRENT_REQUESTS = 1

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36"
)

# Playwright (JS rendering fallback)
DOWNLOAD_HANDLERS = {
    "https": "scrapy_playwright.handler.ScrapyPlaywrightDownloadHandler",
}
TWISTED_REACTOR = "twisted.internet.asyncioreactor.AsyncioSelectorReactor"
PLAYWRIGHT_LAUNCH_OPTIONS = {"headless": True}
PLAYWRIGHT_DEFAULT_NAVIGATION_TIMEOUT = 30_000

# Disable cookies (not needed for price scraping)
COOKIES_ENABLED = False

# HTTP cache (dev only — comment out in production)
# HTTPCACHE_ENABLED = True
# HTTPCACHE_EXPIRATION_SECS = 30
# HTTPCACHE_DIR = ".scrapy_cache"

LOG_LEVEL = "WARNING"
