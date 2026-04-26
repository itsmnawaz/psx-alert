"""
alert_engine.py
───────────────
Compares scraped live prices against the user's portfolio and fires
alerts when:
  1. A stock has dropped ≥ threshold% from the average buy price.
  2. A stock has breached its user-defined stop-loss price.

Deduplication:
  Alerts for a (symbol, trigger) pair are suppressed for
  ALERT_COOLDOWN_MINUTES (default 60) to avoid notification spam.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone, timedelta
from typing import TypeAlias

from app.notifier import AlertPayload, TriggerReason, dispatch_alert

logger = logging.getLogger(__name__)

# ── Types ─────────────────────────────────────────────────────────────────────
PriceMap: TypeAlias = dict[str, float]   # {symbol: current_price}

# ── In-memory cooldown store ──────────────────────────────────────────────────
_last_alerted: dict[tuple[str, str], datetime] = {}
ALERT_COOLDOWN_MINUTES = int(os.getenv("ALERT_COOLDOWN_MINUTES", "60"))


def _is_cooled_down(symbol: str, trigger: TriggerReason) -> bool:
    key = (symbol, trigger.value)
    last = _last_alerted.get(key)
    if last is None:
        return True
    return datetime.now(timezone.utc) - last > timedelta(minutes=ALERT_COOLDOWN_MINUTES)


def _mark_alerted(symbol: str, trigger: TriggerReason) -> None:
    _last_alerted[(symbol, trigger.value)] = datetime.now(timezone.utc)


# ─── Core check ───────────────────────────────────────────────────────────────

def check_portfolio(portfolio: list[dict], price_map: PriceMap) -> list[dict]:
    """
    Evaluate every holding against live prices.
    Fires alerts for breaches and returns a list of alert summaries.

    Parameters
    ----------
    portfolio  : list of holdings from portfolio.json
    price_map  : {symbol: current_price} from the scraper

    Returns
    -------
    list of dicts describing each alert that was dispatched
    """
    drop_threshold: float = float(os.getenv("DROP_PCT_THRESHOLD", "5.0"))
    dispatched = []

    for holding in portfolio:
        symbol: str          = holding["symbol"].upper()
        shares: int          = int(holding["shares"])
        avg_buy: float       = float(holding["avg_buy_price"])
        stop_loss: float | None = (
            float(holding["stop_loss_price"])
            if holding.get("stop_loss_price") is not None
            else None
        )

        current = price_map.get(symbol)
        if current is None:
            logger.debug("No live price found for %s — skipping", symbol)
            continue

        change_pct = ((current - avg_buy) / avg_buy) * 100
        loss_pkr   = (current - avg_buy) * shares   # negative = loss

        triggers_to_fire: list[TriggerReason] = []

        # ── Check 1: Percentage drop from avg buy ─────────────────────
        if change_pct <= -drop_threshold:
            triggers_to_fire.append(TriggerReason.PERCENT_DROP)

        # ── Check 2: Stop-loss breach ─────────────────────────────────
        if stop_loss is not None and current <= stop_loss:
            triggers_to_fire.append(TriggerReason.STOP_LOSS)

        for trigger in triggers_to_fire:
            if not _is_cooled_down(symbol, trigger):
                logger.debug(
                    "Alert for %s (%s) suppressed — cooldown active", symbol, trigger
                )
                continue

            payload = AlertPayload(
                symbol=symbol,
                current_price=current,
                avg_buy_price=avg_buy,
                shares=shares,
                change_pct=change_pct,
                stop_loss_price=stop_loss,
                trigger=trigger,
                portfolio_loss_pkr=loss_pkr,
            )

            logger.warning(
                "ALERT — %s | %s | Current: %.2f | Change: %.2f%%",
                symbol, trigger.value, current, change_pct,
            )

            results = dispatch_alert(payload)
            _mark_alerted(symbol, trigger)

            dispatched.append(
                {
                    "symbol": symbol,
                    "trigger": trigger.value,
                    "current_price": current,
                    "change_pct": round(change_pct, 2),
                    "loss_pkr": round(loss_pkr, 2),
                    "notifications": results,
                }
            )

    return dispatched
