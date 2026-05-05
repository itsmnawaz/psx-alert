"""
main.py
-------
FastAPI application for the PSX Stock Alert System.

Endpoints
---------
GET  /                   -> health check
GET  /portfolio          -> current portfolio with live prices & P&L
GET  /prices             -> latest scraped prices
POST /check              -> manually trigger an alert check
POST /portfolio/update   -> update portfolio at runtime (hot-reload)
GET  /alerts/history     -> recent alert dispatch log
GET  /scheduler/status   -> show next scrape time and scheduler state
POST /scheduler/pause    -> pause automatic checks
POST /scheduler/resume   -> resume automatic checks

Scheduler
---------
APScheduler runs every SCRAPE_INTERVAL_SECONDS but skips execution
outside PSX trading hours (Mon-Fri, 09:30-15:30 PKT).
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Body
from fastapi.middleware.cors import CORSMiddleware
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

# -- Load env ------------------------------------------------------------------
load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
)
logger = logging.getLogger(__name__)

# -- FastAPI app ---------------------------------------------------------------
app = FastAPI(
    title="PSX Stock Alert System",
    description="Scrapes PSX live prices and fires alerts on stop-loss / % drop.",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# -- Global state --------------------------------------------------------------
_latest_prices:   dict[str, float] = {}
_portfolio:       list[dict]       = []
_alert_history:   list[dict]       = []
_last_scraped_at: str | None       = None
_scheduler:       AsyncIOScheduler = AsyncIOScheduler()

PORTFOLIO_FILE  = Path(os.getenv("PORTFOLIO_FILE", "portfolio.json"))
SCRAPE_INTERVAL = int(os.getenv("SCRAPE_INTERVAL_SECONDS", "60"))

# -- Market hours --------------------------------------------------------------
PKT = ZoneInfo("Asia/Karachi")

def _parse_hhmm(val: str, default: tuple) -> tuple:
    """Parse 'HH:MM' string into (hour, minute) tuple."""
    try:
        h, m = val.strip().split(":")
        return (int(h), int(m))
    except Exception:
        return default

MARKET_OPEN          = _parse_hhmm(os.getenv("MARKET_OPEN",          "09:30"), (9,  30))
MARKET_CLOSE_WEEKDAY = _parse_hhmm(os.getenv("MARKET_CLOSE_WEEKDAY", "15:30"), (15, 30))
MARKET_CLOSE_FRIDAY  = _parse_hhmm(os.getenv("MARKET_CLOSE_FRIDAY",  "16:30"), (16, 30))


def _is_market_open() -> bool:
    """
    Return True only during PSX trading hours (PKT).
    Configurable via .env:
      MARKET_OPEN          = 09:30
      MARKET_CLOSE_WEEKDAY = 15:30  (Mon-Thu)
      MARKET_CLOSE_FRIDAY  = 16:30  (Friday)
    """
    now = datetime.now(PKT)
    weekday = now.weekday()   # Mon=0 ... Sun=6
    if weekday >= 5:          # Saturday, Sunday
        return False
    t = (now.hour, now.minute)
    close = MARKET_CLOSE_FRIDAY if weekday == 4 else MARKET_CLOSE_WEEKDAY
    return MARKET_OPEN <= t < close


def _market_status() -> dict:
    now = datetime.now(PKT)
    open_ = _is_market_open()
    return {
        "is_open": open_,
        "current_time_pkt": now.strftime("%Y-%m-%d %H:%M:%S %Z"),
        "trading_hours": "Mon-Thu 09:30-15:30 PKT | Fri 09:30-16:30 PKT",
        "day": now.strftime("%A"),
    }


# -- Portfolio loader ----------------------------------------------------------

def _load_portfolio() -> list[dict]:
    if not PORTFOLIO_FILE.exists():
        logger.warning("Portfolio file not found: %s", PORTFOLIO_FILE)
        return []
    with open(PORTFOLIO_FILE) as f:
        data = json.load(f)
    return data.get("portfolio", [])


# -- Scrape + check job --------------------------------------------------------

async def _scrape_and_check() -> None:
    """
    Called by APScheduler every SCRAPE_INTERVAL seconds.
    Silently skips if the market is closed.
    """
    global _latest_prices, _last_scraped_at

    if not _is_market_open():
        logger.info(
            "Market closed at %s — skipping scrape",
            datetime.now(PKT).strftime("%H:%M %Z"),
        )
        return

    logger.info("Running scheduled scrape (market is open)...")

    try:
        import asyncio
        from scrapers.psx_spider import run_spider_sync

        symbols = [h["symbol"].upper() for h in _portfolio]
        if not symbols:
            logger.warning("Portfolio is empty — nothing to scrape")
            return

        # run_spider_sync uses threads internally — run in executor
        # to avoid blocking FastAPI's async event loop
        loop = asyncio.get_event_loop()
        items: list[dict] = await loop.run_in_executor(
            None, run_spider_sync, symbols
        )

        if not items:
            logger.warning("Scraper returned no items — skipping alert check")
            logger.warning("Last spider stderr (if any): check spider logs above")
            return

        price_map: dict[str, float] = {
            item["symbol"]: item["current_price"]
            for item in items
            if item.get("symbol") and item.get("current_price")
        }
        _latest_prices = price_map
        _last_scraped_at = datetime.now(timezone.utc).isoformat()
        logger.info("Scraped %d symbols", len(price_map))

    except Exception as exc:
        logger.error("Scrape failed: %s", exc)
        return

    try:
        from app.alert_engine import check_portfolio

        alerts = check_portfolio(_portfolio, _latest_prices)
        if alerts:
            _alert_history.extend(alerts)
            if len(_alert_history) > 200:
                del _alert_history[:-200]
        logger.info("Alert check done — %d alert(s) fired", len(alerts))

    except Exception as exc:
        logger.error("Alert engine error: %s", exc)


# -- Lifecycle -----------------------------------------------------------------

@app.on_event("startup")
async def startup():
    global _portfolio
    _portfolio = _load_portfolio()
    logger.info("Loaded %d holdings from %s", len(_portfolio), PORTFOLIO_FILE)

    _scheduler.add_job(
        _scrape_and_check,
        trigger=IntervalTrigger(seconds=SCRAPE_INTERVAL),
        id="scrape_and_check",
        name="PSX scrape + alert check",
        replace_existing=True,
        max_instances=1,
    )
    _scheduler.start()
    logger.info("Scheduler started — interval: %ds (skips outside market hours)", SCRAPE_INTERVAL)


@app.on_event("shutdown")
async def shutdown():
    _scheduler.shutdown(wait=False)
    logger.info("Scheduler stopped")


# -- Endpoints -----------------------------------------------------------------

@app.get("/", tags=["Health"])
async def root() -> dict:
    return {
        "status": "ok",
        "service": "PSX Stock Alert System",
        "last_scraped_at": _last_scraped_at,
        "symbols_tracked": len(_latest_prices),
        "portfolio_size": len(_portfolio),
        "market": _market_status(),
    }


@app.get("/market", tags=["Market"])
async def market_status() -> dict:
    """Current PSX market open/closed status in PKT."""
    return _market_status()


@app.get("/prices", tags=["Market"])
async def get_prices() -> dict:
    """Return the latest scraped prices for all symbols."""
    return {
        "last_scraped_at": _last_scraped_at,
        "count": len(_latest_prices),
        "prices": _latest_prices,
    }


@app.get("/portfolio", tags=["Portfolio"])
async def get_portfolio() -> dict:
    """Return each holding enriched with live price, P&L, and alert status."""
    enriched = []
    for h in _portfolio:
        symbol    = h["symbol"].upper()
        avg_buy   = float(h["avg_buy_price"])
        shares    = int(h["shares"])
        stop_loss = h.get("stop_loss_price")

        current  = _latest_prices.get(symbol)
        pnl      = ((current - avg_buy) * shares) if current else None
        chg_pct  = (((current - avg_buy) / avg_buy) * 100) if current else None

        enriched.append({
            "symbol": symbol,
            "shares": shares,
            "avg_buy_price": avg_buy,
            "stop_loss_price": stop_loss,
            "current_price": current,
            "change_pct": round(chg_pct, 2) if chg_pct is not None else None,
            "unrealised_pnl_pkr": round(pnl, 2) if pnl is not None else None,
            "in_loss": (pnl < 0) if pnl is not None else None,
        })
    return {"holdings": enriched, "last_updated": _last_scraped_at}


@app.post("/check", tags=["Alerts"])
async def manual_check(force: bool = False) -> dict:
    """
    Manually trigger a scrape + alert check right now.
    Set ?force=true to run even outside market hours.
    """
    if not force and not _is_market_open():
        return {
            "message": "Market is currently closed. Use ?force=true to override.",
            "market": _market_status(),
        }
    await _scrape_and_check()
    return {"message": "Check complete", "last_scraped_at": _last_scraped_at}


@app.post("/portfolio/update", tags=["Portfolio"])
async def update_portfolio(holdings: list[dict] = Body(...)) -> dict:
    """Hot-reload the portfolio at runtime without restarting the server."""
    global _portfolio
    _portfolio = holdings
    PORTFOLIO_FILE.write_text(json.dumps({"portfolio": holdings}, indent=2))
    return {"message": f"Portfolio updated — {len(_portfolio)} holdings loaded"}


@app.get("/alerts/history", tags=["Alerts"])
async def alert_history() -> dict:
    """Return the in-memory alert dispatch history (last 200 alerts)."""
    return {"count": len(_alert_history), "alerts": list(reversed(_alert_history))}


@app.get("/scheduler/status", tags=["Scheduler"])
async def scheduler_status() -> dict:
    job = _scheduler.get_job("scrape_and_check")
    return {
        "running": _scheduler.running,
        "next_run": job.next_run_time.isoformat() if job and job.next_run_time else None,
        "interval_seconds": SCRAPE_INTERVAL,
        "market": _market_status(),
    }


@app.post("/scheduler/pause", tags=["Scheduler"])
async def pause_scheduler() -> dict:
    _scheduler.pause()
    return {"message": "Scheduler paused"}


@app.post("/scheduler/resume", tags=["Scheduler"])
async def resume_scheduler() -> dict:
    _scheduler.resume()
    return {"message": "Scheduler resumed"}