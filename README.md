# Lead Form → Telegram + Sheet Automation (demo)

A visitor fills in a web form. The owner gets a Telegram alert, and every lead can be exported to Excel or Google Sheets. Python standard library only.

**This is a demo project, not client work.** Use made-up data.

![Lead Automation Demo cover](cover-square.png)

## What a client version includes

- Landing/form or webhook intake connected to Telegram, Google Sheets/Excel or CRM
- Instant owner alert, deduplication, validation, retry and export
- Admin access protected by secrets; backup and delete-person commands
- Written scope, setup notes and handover

Starting from **80 USDT** for a small form-to-Telegram/Sheets automation. Larger API/CRM workflows are quoted after written scope. Milestone payment in USDT/USDC. Text-only, asynchronous communication.

## What it does

- Validates name, contact (email, @telegram or phone) and message
- Saves the lead before sending anything, then retries failed Telegram alerts every minute
- Ignores the same contact and message repeated within 24 hours
- Exports all leads as CSV, with spreadsheet formulas neutralized
- Accepts leads from other systems through a secret-protected webhook
- Optionally pushes each lead to a Google Sheet

## Routes

| Route | Who | Protection |
| --- | --- | --- |
| `GET /`, `POST /submit` | Website visitors | Rate limit, honeypot, size limits |
| `POST /webhook/leads` | Your other servers | `X-Webhook-Secret` |
| `GET /admin/leads` (latest 50), `GET /admin/export.csv` (all) | Owner | `X-Admin-Secret` |
| `GET /health` | Monitoring | None |

## Run locally

```bash
export ADMIN_SECRET="$(openssl rand -hex 32)"
export WEBHOOK_SECRET="$(openssl rand -hex 32)"
export TELEGRAM_BOT_TOKEN="..."   # from BotFather, never commit
export ADMIN_CHAT_ID="..."        # send /start to the bot once
python3 app.py
# open http://localhost:8080
```

In the same terminal setup:

```bash
curl -X POST localhost:8080/webhook/leads \
  -H 'Content-Type: application/json' -H "X-Webhook-Secret: $WEBHOOK_SECRET" \
  -d '{"name":"Alex","contact":"@alex_dev","message":"I need an order bot for my shop."}'
curl localhost:8080/admin/export.csv -H "X-Admin-Secret: $ADMIN_SECRET" -o leads.csv
```

| Variable | Default | Purpose |
| --- | --- | --- |
| `HOST` / `PORT` | `127.0.0.1` / `8080` | Listen address |
| `DB_PATH` | `leads.db` | SQLite file |
| `WEBHOOK_SECRET` | none (webhook off) | 16+ characters |
| `ADMIN_SECRET` | none (admin off) | 16+ characters |
| `TELEGRAM_BOT_TOKEN`, `ADMIN_CHAT_ID` | none | Telegram alerts |
| `SHEETS_WEBHOOK_URL` | none | Google Sheet push |
| `TRUST_PROXY` | off | Set to `1` only behind your own reverse proxy |

## Google Sheet push (optional)

In a sheet, open Extensions → Apps Script, add this, then deploy as a web app that runs as you and accepts anyone. Put its URL in `SHEETS_WEBHOOK_URL` and keep the URL private: whoever has it can add rows.

```javascript
function doPost(e) {
  const d = JSON.parse(e.postData.contents);
  SpreadsheetApp.getActiveSpreadsheet().getSheets()[0].appendRow(
    [d.id, new Date(d.created_at * 1000), d.name, d.contact, d.service, d.budget, d.message, d.source]);
  return ContentService.createTextOutput("ok");
}
```

## Deploy on a small VPS

Point your domain's DNS at the server and open ports 80 and 443.

```bash
cp .env.example .env && chmod 600 .env   # fill in values and DOMAIN
docker compose -f compose.yaml -f compose.https.yaml up -d --build
docker compose logs -f
```

Backup (copy the file off the server):

```bash
docker compose exec leads python app.py backup /data/backup.db
docker compose cp leads:/data/backup.db ./backup.db
```

Delete one person's data: `docker compose exec leads python app.py delete @their_handle`. This does not remove copies in Telegram, Sheets or backups.

## Limits

- Not a CRM: no lead statuses or follow-up reminders.
- Leads are stored unencrypted.
- A delivery can rarely repeat, for example after a timeout.
- Run one instance. Rate limits reset on restart.
- The honeypot stops only simple bots.

## Tests

```bash
python3 -m unittest -v
```

## Custom builds

Form-to-Telegram, Sheets or CRM automations from 80 USDT, with scope, price and delivery time agreed in writing. Communication is text-only and asynchronous.

## License

MIT
