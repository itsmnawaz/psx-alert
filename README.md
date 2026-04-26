# PSX Stock Alert System

Scrapes **https://dps.psx.com.pk/indices** every minute using **Scrapy + Playwright**,
then fires **email + SMS alerts** via SendGrid / AWS SES / Twilio / AWS SNS whenever
any of your stocks:

- Drops ≥ 5% from your average buy price (configurable), **or**
- Breaches a per-symbol stop-loss price you define

Built with **FastAPI** + **APScheduler** for a clean async HTTP API on top.

---

## Project Structure

```
psx-alert/
├── app/
│   ├── main.py          # FastAPI app + APScheduler
│   ├── alert_engine.py  # P&L checks, dedup, trigger logic
│   └── notifier.py      # SendGrid / SES / Twilio / SNS dispatch
├── scrapers/
│   └── psx_spider.py    # Scrapy spider (static + Playwright fallback)
├── config/
│   └── scrapy_settings.py
├── portfolio.json        ← EDIT THIS with your holdings
├── .env.example          ← Copy to .env and fill in secrets
├── requirements.txt
├── Dockerfile
└── docker-compose.yml
```

---

## Quick Start

### 1. Clone and configure

```bash
git clone <repo>
cd psx-alert
cp .env.example .env
# Edit .env with your credentials (see below)
```

### 2. Edit your portfolio

Open **`portfolio.json`** and fill in your symbols, shares, average buy price,
and optional stop-loss price:

```json
{
  "portfolio": [
    {
      "symbol": "OGDC",
      "shares": 500,
      "avg_buy_price": 185.50,
      "stop_loss_price": 170.00
    },
    {
      "symbol": "PPL",
      "shares": 300,
      "avg_buy_price": 120.00,
      "stop_loss_price": null
    }
  ]
}
```

- `stop_loss_price`: set to a **PKR price** (not a percentage). Set `null` to disable.
- The 5% drop threshold applies to **all** symbols. Change it with `DROP_PCT_THRESHOLD` in `.env`.

---

## Notification Setup — Pick One Email + One SMS

### Option A: SendGrid (Email) — Free tier: 100 emails/day

1. Sign up at https://sendgrid.com
2. Create an API key (Settings → API Keys → Full Access)
3. Verify your sender email (Settings → Sender Authentication)

```env
NOTIFICATION_CHANNEL=sendgrid
SENDGRID_API_KEY=SG.xxxxxxxxxxxxxxxx
SENDGRID_FROM_EMAIL=alerts@yourdomain.com
ALERT_TO_EMAIL=you@gmail.com
```

### Option B: AWS SES (Email) — Free tier: 62,000 emails/month (when sent from EC2)

1. Go to AWS Console → SES → Verified Identities → verify your email
2. Create IAM credentials with `ses:SendEmail` permission

```env
NOTIFICATION_CHANNEL=ses
AWS_ACCESS_KEY_ID=AKIAxxxxxxxx
AWS_SECRET_ACCESS_KEY=xxxxxxxx
AWS_REGION=us-east-1
SES_FROM_EMAIL=alerts@yourdomain.com
ALERT_TO_EMAIL=you@gmail.com
```

### Option C: Twilio SMS (add on top of any email option)

1. Sign up at https://twilio.com — free trial gives ~$15 credit
2. Get a Twilio phone number

```env
TWILIO_ACCOUNT_SID=ACxxxxxxxxxxxxxxxx
TWILIO_AUTH_TOKEN=xxxxxxxxxxxxxxxx
TWILIO_FROM_PHONE=+1234567890
ALERT_TO_PHONE=+923001234567
```

### Option D: AWS SNS SMS (alternative to Twilio — free tier: 100 SMS/month)

```env
SNS_TOPIC_ARN=arn:aws:sns:us-east-1:123456789:psx-alerts
# OR just set ALERT_TO_PHONE without a topic to direct-send
AWS_ACCESS_KEY_ID=AKIAxxxxxxxx
AWS_SECRET_ACCESS_KEY=xxxxxxxx
AWS_REGION=us-east-1
ALERT_TO_PHONE=+923001234567
```

---

## Running

### Option 1: Local (Python)

```bash
pip install -r requirements.txt
playwright install chromium

# Run the FastAPI server
uvicorn app.main:app --reload --port 8000
```

### Option 2: Docker

```bash
docker compose up -d
docker compose logs -f
```

---

## API Endpoints

| Method | Endpoint            | Description                              |
|--------|---------------------|------------------------------------------|
| GET    | `/`                 | Health check, last scrape time           |
| GET    | `/prices`           | All latest scraped PSX prices            |
| GET    | `/portfolio`        | Holdings with live P&L                   |
| POST   | `/check`            | Manually trigger scrape + alert check    |
| POST   | `/portfolio/update` | Hot-reload portfolio (JSON body)         |
| GET    | `/alerts/history`   | Recent alert dispatch log                |
| GET    | `/scheduler/status` | Next run time, interval                  |
| POST   | `/scheduler/pause`  | Pause auto-checks                        |
| POST   | `/scheduler/resume` | Resume auto-checks                       |

Swagger UI: http://localhost:8000/docs

---

## Configuration Reference

| Variable                  | Default    | Description                              |
|---------------------------|------------|------------------------------------------|
| `NOTIFICATION_CHANNEL`    | `sendgrid` | `sendgrid` or `ses`                      |
| `SCRAPE_INTERVAL_SECONDS` | `60`       | How often to scrape PSX                  |
| `DROP_PCT_THRESHOLD`      | `5.0`      | % drop from avg buy price to trigger     |
| `ALERT_COOLDOWN_MINUTES`  | `60`       | Suppress repeat alerts per symbol        |
| `PORTFOLIO_FILE`          | `portfolio.json` | Path to your holdings file         |

---

## How It Works

```
APScheduler (every 60s)
       │
       ▼
  Scrapy Spider ──► https://dps.psx.com.pk/indices
       │              Strategy 1: embedded JSON in <script>
       │              Strategy 2: HTML <table> parsing
       │              Fallback:   Playwright JS rendering
       │
       ▼
  Price Map {SYMBOL: current_price}
       │
       ▼
  Alert Engine
    ├─ change_pct = (current - avg_buy) / avg_buy × 100
    ├─ Trigger if change_pct ≤ -DROP_PCT_THRESHOLD
    └─ Trigger if current ≤ stop_loss_price
       │
       ▼
  Notifier (deduped via cooldown)
    ├─ SendGrid / AWS SES  (email)
    └─ Twilio / AWS SNS    (SMS)
```

---

## Notes

- **Market hours**: PSX trades Mon–Fri, 09:30–15:30 PKT. You may want to pause
  the scheduler outside market hours with `POST /scheduler/pause`.
- **Playwright**: only activates as a fallback if the static HTML parse yields
  no prices. First run will download Chromium (~130 MB).
- **Alert cooldown**: the same alert won't fire again for 60 minutes (configurable)
  to prevent SMS/email flooding.
