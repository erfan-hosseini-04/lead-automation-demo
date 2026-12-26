#!/usr/bin/env python3
"""Lead form -> Telegram + sheet automation demo.

Demo project, not client work. Python standard library only.

The public form (index.html) posts to /submit; other servers post to
/webhook/leads with a secret. Each lead is validated, deduplicated, stored
in SQLite, sent to a Telegram admin chat (with retries),
and available as a CSV export that opens in Google Sheets / Excel.
Optional sheet sync posts JSON to an Apps Script-style webhook URL.
"""
from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MAX_BODY = 16_384
MIN_SECRET = 16
DEDUPE_SECONDS = 86_400
LIMITS = {"name": 80, "contact": 120, "service": 80, "budget": 40, "message": 2_000}
CONTACT_RE = re.compile(r"^(@[A-Za-z0-9_]{3,32}|[^@\s]+@[^@\s]+\.[^@\s]+|\+?[0-9][0-9\s\-()]{6,19})$")


@dataclass
class Lead:
    name: str
    contact: str
    message: str
    service: str = ""
    budget: str = ""
    source: str = "website-form"
    id: int | None = None
    created_at: int = 0

    @property
    def fingerprint(self) -> str:
        raw = f"{self.contact.strip().lower()}|{self.message.strip().lower()}"
        return hashlib.sha256(raw.encode()).hexdigest()


def validate_lead(data: dict) -> Lead:
    if not isinstance(data, dict):
        raise ValueError("payload must be an object")
    if str(data.get("website", "")).strip():  # honeypot field humans never fill
        raise ValueError("spam detected")
    values = {}
    for field, limit in LIMITS.items():
        value = str(data.get(field, "") or "").strip()
        if field != "message":  # no fake lines in the Telegram alert
            value = " ".join(value.split())
        if len(value) > limit:
            raise ValueError(f"{field} is too long (max {limit})")
        values[field] = value
    if len(values["name"]) < 2:
        raise ValueError("name is required")
    contact = values["contact"]
    is_phone = not contact.startswith("@") and "@" not in contact
    if not CONTACT_RE.match(contact) or (is_phone and sum(c.isdigit() for c in contact) < 7):
        raise ValueError("contact must be an email, @telegram handle, or phone number")
    if len(values["message"]) < 5:
        raise ValueError("message is too short")
    return Lead(**values)


def check_secret(provided: str | None, expected: str) -> bool:
    """False when no secret is configured: protected routes stay closed."""
    if not expected or not provided:
        return False
    return hmac.compare_digest(provided.encode(), expected.encode())


def log(message: str) -> None:
    """Never pass lead data, tokens or URLs to this function."""
    print(message, file=sys.stderr, flush=True)


class RateLimiter:
    def __init__(self, limit: int = 10, window: int = 60):
        self.limit, self.window = limit, window
        self.hits: dict[str, deque] = defaultdict(deque)
        self.lock = threading.Lock()

    def allow(self, key: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self.lock:
            if len(self.hits) > 10_000:  # drop idle clients
                for old in [k for k, v in self.hits.items()
                            if not v or v[-1] <= now - self.window]:
                    del self.hits[old]
            bucket = self.hits[key]
            while bucket and bucket[0] <= now - self.window:
                bucket.popleft()
            if len(bucket) >= self.limit:
                return False
            bucket.append(now)
            return True


def _lead(row: sqlite3.Row) -> Lead:
    return Lead(row["name"], row["contact"], row["message"], row["service"],
                row["budget"], row["source"], row["id"], row["created_at"])


class LeadStore:
    """One SQLite connection shared by all threads, so every use takes the lock."""

    def __init__(self, db_path: str = "leads.db"):
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self.lock, self.conn:
            self.conn.execute(
                """CREATE TABLE IF NOT EXISTS leads(
                     id INTEGER PRIMARY KEY AUTOINCREMENT,
                     fingerprint TEXT UNIQUE NOT NULL,
                     name TEXT, contact TEXT, service TEXT, budget TEXT,
                     message TEXT, source TEXT, created_at INTEGER)"""
            )
            columns = [r["name"] for r in self.conn.execute("PRAGMA table_info(leads)")]
            for column in ("telegram_sent", "sheet_sent"):
                if column not in columns:
                    self.conn.execute(
                        f"ALTER TABLE leads ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
                    # Do not re-send leads received before this upgrade.
                    self.conn.execute(f"UPDATE leads SET {column}=1")

    def add(self, lead: Lead, now: int | None = None) -> tuple[Lead, bool]:
        """Return (lead, created). A repeat within 24 hours returns the old row."""
        lead.created_at = int(time.time()) if now is None else now
        with self.lock, self.conn:
            row = self.conn.execute(
                "SELECT * FROM leads WHERE fingerprint LIKE ? AND created_at > ?",
                (lead.fingerprint + "%", lead.created_at - DEDUPE_SECONDS)).fetchone()
            if row:
                return _lead(row), False
            cur = self.conn.execute(
                "INSERT INTO leads(fingerprint,name,contact,service,budget,message,source,created_at)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (f"{lead.fingerprint}:{lead.created_at}", lead.name, lead.contact,
                 lead.service, lead.budget, lead.message, lead.source, lead.created_at))
            lead.id = cur.lastrowid
        return lead, True

    def list(self, limit: int | None = 50) -> list[Lead]:
        """Newest first. limit=None returns everything (used by the export)."""
        limit = -1 if limit is None else max(1, min(limit, 500))
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM leads ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [_lead(r) for r in rows]

    def pending(self, column: str) -> list[Lead]:
        assert column in ("telegram_sent", "sheet_sent")
        with self.lock:
            rows = self.conn.execute(
                f"SELECT * FROM leads WHERE {column}=0 ORDER BY id LIMIT 100").fetchall()
        return [_lead(r) for r in rows]

    def mark(self, column: str, lead_id: int) -> None:
        assert column in ("telegram_sent", "sheet_sent")
        with self.lock, self.conn:
            self.conn.execute(f"UPDATE leads SET {column}=1 WHERE id=?", (lead_id,))

    def delete(self, contact: str) -> int:
        with self.lock, self.conn:
            return self.conn.execute("DELETE FROM leads WHERE lower(contact)=lower(?)",
                                     (contact.strip(),)).rowcount

    def backup(self, path: str) -> None:
        target = sqlite3.connect(path)
        with self.lock:
            self.conn.backup(target)
        target.close()


def format_telegram_message(lead: Lead) -> str:
    lines = ["🔔 New lead", f"Name: {lead.name}", f"Contact: {lead.contact}"]
    if lead.service:
        lines.append(f"Service: {lead.service}")
    if lead.budget:
        lines.append(f"Budget: {lead.budget}")
    lines += ["", lead.message, "", f"Lead #{lead.id} · {lead.source}"]
    return "\n".join(lines)[:4096]


def send_telegram(text: str, token: str, chat_id: str, opener=urllib.request.urlopen) -> bool:
    if not token or not chat_id:
        return False
    body = urllib.parse.urlencode({"chat_id": chat_id, "text": text,
                                   "disable_web_page_preview": "true"}).encode()
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage", data=body)
    try:
        with opener(req, timeout=10) as resp:
            return resp.status == 200
    except Exception as exc:
        log(f"Telegram send failed: {type(exc).__name__} {getattr(exc, 'code', '')}")
        return False


def sync_sheet(lead: Lead, webhook_url: str, opener=urllib.request.urlopen) -> bool:
    """Optional Google Sheets sync via an Apps Script web-app URL."""
    if not webhook_url:
        return False
    # Sheets runs text starting with "=" as a formula, so neutralize it here too.
    fields = ("name", "contact", "service", "budget", "message", "source")
    payload = json.dumps({
        "id": lead.id, "created_at": lead.created_at,
        **{f: _csv_safe(getattr(lead, f)) for f in fields},
    }).encode()
    req = urllib.request.Request(webhook_url, data=payload,
                                 headers={"Content-Type": "application/json"})
    try:
        with opener(req, timeout=10) as resp:
            return resp.status in (200, 201)
    except Exception as exc:
        log(f"Sheet sync failed: {type(exc).__name__} {getattr(exc, 'code', '')}")
        return False


def _csv_safe(value: str) -> str:
    text = str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def leads_to_csv(leads: list[Lead]) -> str:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["id", "created_at", "name", "contact", "service", "budget", "message", "source"])
    for lead in leads:
        created = datetime.fromtimestamp(lead.created_at, timezone.utc)
        writer.writerow([lead.id, created.strftime("%Y-%m-%d %H:%M:%S UTC"),
                         _csv_safe(lead.name),
                         _csv_safe(lead.contact), _csv_safe(lead.service),
                         _csv_safe(lead.budget), _csv_safe(lead.message),
                         _csv_safe(lead.source)])
    return out.getvalue()


def deliver(lead: Lead, store: LeadStore, column: str, send) -> bool:
    ok = bool(send(lead))
    if ok:
        store.mark(column, lead.id)
    return ok


def deliver_pending(store: LeadStore, notify=None, sheet=None) -> None:
    if notify:
        for lead in store.pending("telegram_sent"):
            deliver(lead, store, "telegram_sent",
                    lambda item: notify(format_telegram_message(item)))
    if sheet:
        for lead in store.pending("sheet_sent"):
            deliver(lead, store, "sheet_sent", sheet)


def process_lead(data: dict, store: LeadStore, notify=None, sheet=None) -> dict:
    lead, created = store.add(validate_lead(data))
    notified = sheet_synced = False
    if created:
        if notify:
            notified = deliver(lead, store, "telegram_sent",
                               lambda item: notify(format_telegram_message(item)))
        if sheet:
            sheet_synced = deliver(lead, store, "sheet_sent", sheet)
    return {"ok": True, "id": lead.id, "duplicate": not created,
            "telegram_notified": notified, "sheet_synced": sheet_synced}


def make_handler(store: LeadStore, secret: str, limiter: RateLimiter,
                 admin_secret: str = "", form_html: str = "",
                 wake: threading.Event | None = None, trust_proxy: bool = False):
    auth_failures = RateLimiter(limit=5, window=300)

    class Handler(BaseHTTPRequestHandler):
        timeout = 15  # drop slow or stalled clients
        server_version, sys_version = "lead-demo", ""

        def log_message(self, *args):  # request lines can contain personal data
            pass

        def _client(self) -> str:
            # Only trust the header when our own proxy sets it.
            forwarded = self.headers.get("X-Forwarded-For", "")
            if trust_proxy and forwarded:
                return forwarded.split(",")[-1].strip()
            return self.client_address[0]

        def _send(self, code: int, body: bytes, content_type: str):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj: dict):
            self._send(code, json.dumps(obj).encode(), "application/json")

        def _error(self, code: int, message: str):
            self._json(code, {"ok": False, "error": message})

        def _authorized(self, header: str, expected: str) -> bool:
            key = self._client()
            with auth_failures.lock:
                recent = [t for t in auth_failures.hits.get(key, ())
                          if t > time.time() - auth_failures.window]
            if len(recent) >= auth_failures.limit:
                self._error(429, "too many failed attempts")
            elif check_secret(self.headers.get(header), expected):
                return True
            else:
                auth_failures.allow(key)
                self._error(401, "bad or missing secret")
            return False

        def do_GET(self):
            path = urllib.parse.urlparse(self.path).path
            if path == "/health":
                return self._json(200, {"ok": True})
            if path in ("/", "/index.html"):
                return self._send(200, form_html.encode(), "text/html; charset=utf-8")
            if path not in ("/admin/leads", "/admin/export.csv"):
                return self._error(404, "not found")
            if not self._authorized("X-Admin-Secret", admin_secret):
                return
            if path.endswith(".csv"):  # BOM so Excel reads non-English text
                return self._send(200, leads_to_csv(store.list(None)).encode("utf-8-sig"),
                                  "text/csv; charset=utf-8")
            return self._json(200, {"ok": True, "leads": [
                {"id": l.id, "name": l.name, "contact": l.contact,
                 "service": l.service, "budget": l.budget,
                 "message": l.message, "created_at": l.created_at}
                for l in store.list()]})

        def do_POST(self):
            path = urllib.parse.urlparse(self.path).path
            if path not in ("/submit", "/webhook/leads"):
                return self._error(404, "not found")
            if path == "/webhook/leads":
                if not self._authorized("X-Webhook-Secret", secret):
                    return
            if not limiter.allow(self._client()):
                return self._error(429, "rate limited")
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return self._error(400, "bad Content-Length")
            if not 0 < length <= MAX_BODY:
                return self._error(413, "bad body size")
            try:
                raw = self.rfile.read(length)
                if "application/json" in (self.headers.get("Content-Type") or ""):
                    data = json.loads(raw)
                elif path == "/webhook/leads":
                    data = {k: v[0] for k, v in
                            urllib.parse.parse_qs(raw.decode()).items()}
                else:  # JSON only: other sites cannot post it without CORS
                    return self._error(415, "send JSON")
                if (path == "/submit" and isinstance(data, dict)
                        and str(data.get("website", "")).strip()):
                    log("Honeypot submission dropped")
                    return self._json(200, {"ok": True})  # do not tip off bots
                lead, created = store.add(validate_lead(data))
            except (ValueError, RecursionError) as exc:
                message = str(exc) if type(exc) is ValueError else "invalid body"
                return self._error(400, message)
            except sqlite3.Error as exc:
                log(f"Database error: {type(exc).__name__}")
                return self._error(503, "temporarily unavailable")
            if created and wake:
                wake.set()
            if path == "/submit":
                return self._json(200, {"ok": True})
            return self._json(201 if created else 200,
                              {"ok": True, "id": lead.id, "duplicate": not created})

    return Handler


def delivery_worker(store: LeadStore, wake: threading.Event, notify, sheet) -> None:
    """Send new leads at once and retry failed ones every minute."""
    while True:
        wake.clear()
        try:
            deliver_pending(store, notify, sheet)
        except Exception as exc:
            log(f"Delivery error: {type(exc).__name__}")
        wake.wait(60)


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    store = LeadStore(os.environ.get("DB_PATH", "leads.db"))
    if argv[:1] == ["delete"] and len(argv) == 2:
        print(f"Deleted {store.delete(argv[1])} lead(s)")
        return
    if argv[:1] == ["backup"] and len(argv) == 2:
        store.backup(argv[1])
        print("Backup written")
        return
    if argv:
        raise SystemExit("usage: app.py [delete CONTACT | backup FILE]")

    secret = os.environ.get("WEBHOOK_SECRET", "")
    admin_secret = os.environ.get("ADMIN_SECRET", "")
    for name, value in (("WEBHOOK_SECRET", secret), ("ADMIN_SECRET", admin_secret)):
        if value and len(value) < MIN_SECRET:
            raise SystemExit(f"{name} must be at least {MIN_SECRET} characters")
        if not value:
            log(f"{name} not set: the routes it protects are disabled")
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat = os.environ.get("ADMIN_CHAT_ID", "")
    sheet_url = os.environ.get("SHEETS_WEBHOOK_URL", "")
    if sheet_url and not sheet_url.startswith("https://"):
        raise SystemExit("SHEETS_WEBHOOK_URL must start with https://")
    notify = (lambda text: send_telegram(text, token, chat)) if token and chat else None
    sheet = (lambda lead: sync_sheet(lead, sheet_url)) if sheet_url else None
    if not notify:
        log("Telegram not configured: leads are stored but not sent")

    wake = threading.Event()
    threading.Thread(target=delivery_worker, args=(store, wake, notify, sheet),
                     daemon=True).start()
    form = Path(__file__).with_name("index.html")
    handler = make_handler(
        store, secret, RateLimiter(), admin_secret=admin_secret,
        form_html=form.read_text(encoding="utf-8") if form.exists() else "",
        wake=wake, trust_proxy=os.environ.get("TRUST_PROXY") == "1")
    port = int(os.environ.get("PORT", "8080"))
    host = os.environ.get("HOST", "127.0.0.1")
    print(f"Lead automation demo on http://{host}:{port}", flush=True)
    ThreadingHTTPServer((host, port), handler).serve_forever()


if __name__ == "__main__":
    main()
