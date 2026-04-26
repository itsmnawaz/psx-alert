"""
notifier.py
───────────
Unified alert dispatcher.

Channels (configure via .env):
  • Email  — SendGrid  (NOTIFICATION_CHANNEL=sendgrid)
  • Email  — AWS SES   (NOTIFICATION_CHANNEL=ses)
  • SMS    — Twilio    (add TWILIO_* vars)
  • SMS    — AWS SNS   (add SNS_TOPIC_ARN)

At least one channel must be configured; multiple can fire simultaneously.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from enum import Enum

logger = logging.getLogger(__name__)


# ─── Data model ───────────────────────────────────────────────────────────────

class TriggerReason(str, Enum):
    PERCENT_DROP = "5%+ drop from avg buy price"
    STOP_LOSS    = "Stop-loss price breached"


@dataclass
class AlertPayload:
    symbol: str
    current_price: float
    avg_buy_price: float
    shares: int
    change_pct: float          # vs avg buy price
    stop_loss_price: float | None
    trigger: TriggerReason
    portfolio_loss_pkr: float  # unrealised loss in PKR


# ─── Formatters ───────────────────────────────────────────────────────────────

def _subject(p: AlertPayload) -> str:
    emoji = "🔴" if p.trigger == TriggerReason.STOP_LOSS else "⚠️"
    return (
        f"{emoji} PSX Alert: {p.symbol} — {p.trigger.value} "
        f"| Current: PKR {p.current_price:,.2f}"
    )


def _body_html(p: AlertPayload) -> str:
    color = "#dc2626" if p.change_pct < -5 else "#f97316"
    return f"""
<html><body style="font-family:Arial,sans-serif;background:#0f172a;color:#e2e8f0;padding:32px;">
  <div style="max-width:520px;margin:auto;background:#1e293b;border-radius:12px;
              border:1px solid #334155;padding:28px;">
    <h2 style="color:{color};margin:0 0 8px 0;">PSX Stock Alert</h2>
    <p style="color:#94a3b8;margin:0 0 24px 0;font-size:13px;">
      {p.trigger.value}
    </p>

    <table style="width:100%;border-collapse:collapse;">
      <tr><td style="padding:8px 0;color:#94a3b8;">Symbol</td>
          <td style="padding:8px 0;font-weight:700;font-size:18px;">{p.symbol}</td></tr>
      <tr><td style="padding:8px 0;color:#94a3b8;">Current Price</td>
          <td style="padding:8px 0;color:{color};font-weight:700;">
            PKR {p.current_price:,.2f}</td></tr>
      <tr><td style="padding:8px 0;color:#94a3b8;">Avg Buy Price</td>
          <td style="padding:8px 0;">PKR {p.avg_buy_price:,.2f}</td></tr>
      <tr><td style="padding:8px 0;color:#94a3b8;">Change</td>
          <td style="padding:8px 0;color:{color};">{p.change_pct:+.2f}%</td></tr>
      <tr><td style="padding:8px 0;color:#94a3b8;">Shares Held</td>
          <td style="padding:8px 0;">{p.shares:,}</td></tr>
      {"<tr><td style='padding:8px 0;color:#94a3b8;'>Stop-Loss</td>" +
       f"<td style='padding:8px 0;color:#ef4444;'>PKR {p.stop_loss_price:,.2f}</td></tr>"
       if p.stop_loss_price else ""}
      <tr style="border-top:1px solid #334155;">
        <td style="padding:12px 0 0;color:#94a3b8;">Unrealised Loss</td>
        <td style="padding:12px 0 0;color:#ef4444;font-weight:700;font-size:16px;">
          −PKR {abs(p.portfolio_loss_pkr):,.0f}</td></tr>
    </table>

    <p style="margin:24px 0 0;font-size:11px;color:#475569;">
      Sent by PSX Alert System • Review your position on PSX.
    </p>
  </div>
</body></html>
"""


def _body_text(p: AlertPayload) -> str:
    stop = f"\nStop-Loss : PKR {p.stop_loss_price:,.2f}" if p.stop_loss_price else ""
    return (
        f"PSX ALERT — {p.symbol}\n"
        f"Trigger   : {p.trigger.value}\n"
        f"Current   : PKR {p.current_price:,.2f}\n"
        f"Avg Buy   : PKR {p.avg_buy_price:,.2f}\n"
        f"Change    : {p.change_pct:+.2f}%\n"
        f"Shares    : {p.shares:,}{stop}\n"
        f"Loss (PKR): -{abs(p.portfolio_loss_pkr):,.0f}"
    )


def _sms_text(p: AlertPayload) -> str:
    return (
        f"PSX {p.trigger.value}: {p.symbol} @ PKR {p.current_price:,.2f} "
        f"({p.change_pct:+.2f}%) | Loss: -PKR {abs(p.portfolio_loss_pkr):,.0f}"
    )


# ─── SendGrid ─────────────────────────────────────────────────────────────────

def _send_sendgrid(p: AlertPayload) -> bool:
    try:
        from sendgrid import SendGridAPIClient
        from sendgrid.helpers.mail import Mail, Content

        api_key   = os.environ["SENDGRID_API_KEY"]
        from_addr = os.environ["SENDGRID_FROM_EMAIL"]
        to_addr   = os.environ["ALERT_TO_EMAIL"]

        message = Mail(
            from_email=from_addr,
            to_emails=to_addr,
            subject=_subject(p),
        )
        message.add_content(Content("text/plain", _body_text(p)))
        message.add_content(Content("text/html",  _body_html(p)))

        sg = SendGridAPIClient(api_key)
        resp = sg.send(message)
        logger.info("SendGrid email sent (status %s)", resp.status_code)
        return resp.status_code in (200, 202)
    except Exception as exc:
        logger.error("SendGrid error: %s", exc)
        return False


# ─── AWS SES ──────────────────────────────────────────────────────────────────

def _send_ses(p: AlertPayload) -> bool:
    try:
        import boto3

        client = boto3.client(
            "ses",
            region_name=os.getenv("AWS_REGION", "us-east-1"),
            aws_access_key_id=os.environ["AWS_ACCESS_KEY_ID"],
            aws_secret_access_key=os.environ["AWS_SECRET_ACCESS_KEY"],
        )
        client.send_email(
            Source=os.environ["SES_FROM_EMAIL"],
            Destination={"ToAddresses": [os.environ["ALERT_TO_EMAIL"]]},
            Message={
                "Subject": {"Data": _subject(p), "Charset": "UTF-8"},
                "Body": {
                    "Text": {"Data": _body_text(p), "Charset": "UTF-8"},
                    "Html": {"Data": _body_html(p), "Charset": "UTF-8"},
                },
            },
        )
        logger.info("AWS SES email sent for %s", p.symbol)
        return True
    except Exception as exc:
        logger.error("AWS SES error: %s", exc)
        return False


# ─── Twilio SMS ───────────────────────────────────────────────────────────────

def _send_twilio_sms(p: AlertPayload) -> bool:
    try:
        from twilio.rest import Client

        client = Client(
            os.environ["TWILIO_ACCOUNT_SID"],
            os.environ["TWILIO_AUTH_TOKEN"],
        )
        msg = client.messages.create(
            body=_sms_text(p),
            from_=os.environ["TWILIO_FROM_PHONE"],
            to=os.environ["ALERT_TO_PHONE"],
        )
        logger.info("Twilio SMS sent (SID %s)", msg.sid)
        return True
    except Exception as exc:
        logger.error("Twilio SMS error: %s", exc)
        return False


# ─── AWS SNS SMS ──────────────────────────────────────────────────────────────

def _send_sns(p: AlertPayload) -> bool:
    try:
        import boto3

        client = boto3.client(
            "sns",
            region_name=os.getenv("AWS_REGION", "us-east-1"),
            aws_access_key_id=os.environ["AWS_ACCESS_KEY_ID"],
            aws_secret_access_key=os.environ["AWS_SECRET_ACCESS_KEY"],
        )

        topic_arn = os.getenv("SNS_TOPIC_ARN")
        phone     = os.getenv("ALERT_TO_PHONE")

        if topic_arn:
            client.publish(TopicArn=topic_arn, Message=_sms_text(p), Subject=_subject(p))
        elif phone:
            client.publish(PhoneNumber=phone, Message=_sms_text(p))
        else:
            logger.warning("SNS: no SNS_TOPIC_ARN or ALERT_TO_PHONE configured")
            return False

        logger.info("AWS SNS SMS sent for %s", p.symbol)
        return True
    except Exception as exc:
        logger.error("AWS SNS error: %s", exc)
        return False


# ─── Public dispatcher ────────────────────────────────────────────────────────

def dispatch_alert(payload: AlertPayload) -> dict[str, bool]:
    """
    Fire all configured notification channels.
    Returns a dict of {channel: success}.
    """
    results: dict[str, bool] = {}
    channel = os.getenv("NOTIFICATION_CHANNEL", "sendgrid").lower()

    # ── Email ──────────────────────────────────────────────────────────
    if channel == "sendgrid" and os.getenv("SENDGRID_API_KEY"):
        results["sendgrid_email"] = _send_sendgrid(payload)
    elif channel == "ses" and os.getenv("AWS_ACCESS_KEY_ID"):
        results["ses_email"] = _send_ses(payload)

    # ── SMS (optional, additive) ───────────────────────────────────────
    if os.getenv("TWILIO_ACCOUNT_SID"):
        results["twilio_sms"] = _send_twilio_sms(payload)

    if os.getenv("SNS_TOPIC_ARN") or (
        os.getenv("AWS_ACCESS_KEY_ID") and os.getenv("ALERT_TO_PHONE")
        and not os.getenv("TWILIO_ACCOUNT_SID")
    ):
        results["sns_sms"] = _send_sns(payload)

    if not results:
        logger.error(
            "No notification channel is configured! "
            "Set NOTIFICATION_CHANNEL and provider credentials in .env"
        )

    return results
