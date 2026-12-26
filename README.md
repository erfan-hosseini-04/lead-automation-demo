# Lead Form → Telegram + Sheet Automation (demo)

A website form submission becomes an instant Telegram alert for the owner and a
row you can export to Google Sheets/Excel. Python standard library only.

**This is a demo project, not client work.** Sample data only; no real leads.

![Lead Automation Demo cover](cover-square.png)

## What it does

| Step | Behavior |
| --- | --- |
| Visitor submits `index.html` form | POST to `/webhook/leads` (JSON or form-encoded) |
| Validation | Name, contact (email / @telegram / phone), message; length caps; honeypot anti-spam field |
| Deduplication | Same contact + message returns the existing lead instead of alerting twice |
| Storage | SQLite (`leads.db`) |
| Telegram alert | Instant admin notification with name, contact, service, budget, message |
| Sheet export | `GET /admin/export.csv` (opens in Google Sheets/Excel), formula-injection neutralized |
| Optional sheet sync | POSTs each lead as JSON to `SHEETS_WEBHOOK_URL` (e.g. a Google Apps Script web app) |
| Admin list | `GET /admin/leads` JSON, protected by admin secret |

## Security

- Shared-secret header: send `X-Webhook-Secret` when `WEBHOOK_SECRET` is set.
  Admin endpoints require `X-Admin-Secret` and stay disabled until a secret is configured.
- Per-IP rate limiting, 16 KB body cap, input length caps, CSV formula neutralization.
- No secrets in code; everything comes from environment variables.

## Honest limits

- This is not a CRM: no pipeline stages, follow-up reminders, or payments.
- Sheet sync is CSV export by default; live Google Sheets sync needs your own
  Apps Script webhook URL (or a custom build with Google API credentials).
- Leads are stored unencrypted in SQLite; put the service behind HTTPS
  (reverse proxy) before collecting real customer data.

## Run locally

```bash
export WEBHOOK_SECRET="change-me"
export TELEGRAM_BOT_TOKEN="..."   # from BotFather, never commit
export ADMIN_CHAT_ID="..."        # admin must /start the bot once
python3 app.py
# open http://localhost:8080
```

| Variable | Default | Purpose |
| --- | --- | --- |
| `PORT` | `8080` | HTTP port |
| `DB_PATH` | `leads.db` | SQLite file |
| `WEBHOOK_SECRET` | none (demo mode) | Webhook + admin secret |
| `TELEGRAM_BOT_TOKEN` | none | Enables Telegram alerts |
| `ADMIN_CHAT_ID` | none | Receives lead alerts |
| `SHEETS_WEBHOOK_URL` | none | Optional sheet sync webhook |

Test the webhook:

```bash
curl -X POST localhost:8080/webhook/leads \
  -H 'Content-Type: application/json' -H 'X-Webhook-Secret: change-me' \
  -d '{"name":"Alex","contact":"@alex_dev","service":"Telegram order bot","budget":"220 USDT","message":"I need an order bot for my shop."}'
curl localhost:8080/admin/export.csv -H 'X-Admin-Secret: change-me'
```

## Tests

```bash
python3 -m unittest -v
```

Validation, honeypot, secret check, rate limiting, deduplication,
notification formatting (mocked sender), and CSV safety are covered.

## Deploy on a small VPS

```bash
cp .env.example .env   # fill in real values
docker compose up -d --build
```

Put it behind HTTPS (Caddy/Nginx) before using it with real visitors.

## Custom builds

Form-to-Telegram/Sheets/CRM automations, landing pages with lead alerts, and
API workflows can be scoped in writing before work starts. Communication is
text-only and asynchronous.
