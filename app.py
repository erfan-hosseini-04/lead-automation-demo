#!/usr/bin/env python3
"""Lead form -> Telegram + sheet automation demo.

Demo project, not client work. Python standard library only.

A website form (see index.html) posts to /webhook/leads. The lead is
validated, deduplicated, stored in SQLite, sent to a Telegram admin chat,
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
import time
import urllib.parse
import urllib.request
from collections import defaultdict, deque
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MAX_BODY = 16_384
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
        if len(value) > limit:
            raise ValueError(f"{field} is too long (max {limit})")
        values[field] = value
    if len(values["name"]) < 2:
        raise ValueError("name is required")
    if not CONTACT_RE.match(values["contact"]):
        raise ValueError("contact must be an email, @telegram handle, or phone number")
    if len(values["message"]) < 5:
        raise ValueError("message is too short")
    return Lead(**values)


def check_secret(provided: str | None, expected: str) -> bool:
    if not expected:
        return True  # demo mode; set WEBHOOK_SECRET in production
    return bool(provided) and hmac.compare_digest(provided, expected)


class RateLimiter:
    def __init__(self, limit: int = 10, window: int = 60):
        self.limit, self.window = limit, window
        self.hits: dict[str, deque] = defaultdict(deque)

    def allow(self, key: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        bucket = self.hits[key]
        while bucket and bucket[0] <= now - self.window:
            bucket.popleft()
        if len(bucket) >= self.limit:
            return False
        bucket.append(now)
        return True


class LeadStore:
    def __init__(self, db_path: str = "leads.db"):
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS leads(
                 id INTEGER PRIMARY KEY AUTOINCREMENT,
                 fingerprint TEXT UNIQUE NOT NULL,
                 name TEXT, contact TEXT, service TEXT, budget TEXT,
                 message TEXT, source TEXT, created_at INTEGER)"""
        )
        self.conn.commit()

    def add(self, lead: Lead) -> tuple[Lead, bool]:
        """Return (lead, created). Duplicate fingerprint returns existing row."""
        lead.created_at = int(time.time())
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO leads(fingerprint,name,contact,service,budget,message,source,created_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (lead.fingerprint, lead.name, lead.contact, lead.service,
             lead.budget, lead.message, lead.source, lead.created_at),
        )
        self.conn.commit()
        row = self.conn.execute(
            "SELECT * FROM leads WHERE fingerprint=?", (lead.fingerprint,)
        ).fetchone()
        stored = Lead(row["name"], row["contact"], row["message"], row["service"],
                      row["budget"], row["source"], row["id"], row["created_at"])
        return stored, cur.rowcount == 1

    def list(self, limit: int = 50) -> list[Lead]:
        rows = self.conn.execute(
            "SELECT * FROM leads ORDER BY id DESC LIMIT ?", (max(1, min(limit, 500)),)
        ).fetchall()
        return [Lead(r["name"], r["contact"], r["message"], r["service"], r["budget"],
                     r["source"], r["id"], r["created_at"]) for r in rows]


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
    body = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode()
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage", data=body)
    try:
        with opener(req, timeout=10) as resp:
            return resp.status == 200
    except Exception:
        return False


def sync_sheet(lead: Lead, webhook_url: str, opener=urllib.request.urlopen) -> bool:
    """Optional Google Sheets sync via an Apps Script web-app URL."""
    if not webhook_url:
        return False
    payload = json.dumps({
        "id": lead.id, "name": lead.name, "contact": lead.contact,
        "service": lead.service, "budget": lead.budget,
        "message": lead.message, "source": lead.source,
        "created_at": lead.created_at,
    }).encode()
    req = urllib.request.Request(webhook_url, data=payload,
                                 headers={"Content-Type": "application/json"})
    try:
        with opener(req, timeout=10) as resp:
            return resp.status in (200, 201, 302)
    except Exception:
        return False


def _csv_safe(value: str) -> str:
    text = str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def leads_to_csv(leads: list[Lead]) -> str:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["id", "created_at", "name", "contact", "service", "budget", "message", "source"])
    for lead in leads:
        writer.writerow([lead.id, lead.created_at, _csv_safe(lead.name),
                         _csv_safe(lead.contact), _csv_safe(lead.service),
                         _csv_safe(lead.budget), _csv_safe(lead.message),
                         _csv_safe(lead.source)])
    return out.getvalue()


def process_lead(data: dict, store: LeadStore, notify=None, sheet=None) -> dict:
    lead, created = store.add(validate_lead(data))
    notified = sheet_synced = False
    if created:
        if notify:
            notified = bool(notify(format_telegram_message(lead)))
        if sheet:
            sheet_synced = bool(sheet(lead))
    return {"ok": True, "id": lead.id, "duplicate": not created,
            "telegram_notified": notified, "sheet_synced": sheet_synced}


def make_handler(store: LeadStore, secret: str, limiter: RateLimiter,
                 notify=None, sheet=None, form_html: str = ""):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # keep demo logs quiet
            pass

        def _send(self, code: int, body: bytes, content_type: str):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj: dict):
            self._send(code, json.dumps(obj).encode(), "application/json")

        def _admin_ok(self) -> bool:
            # Admin endpoints require a configured secret; never open by default.
            return bool(secret) and check_secret(
                self.headers.get("X-Admin-Secret"), secret)

        def do_GET(self):
            path = urllib.parse.urlparse(self.path).path
            if path == "/health":
                return self._json(200, {"ok": True})
            if path in ("/", "/index.html"):
                return self._send(200, form_html.encode(), "text/html; charset=utf-8")
            if path in ("/admin/leads", "/admin/export.csv"):
                if not self._admin_ok():
                    return self._json(401, {"ok": False, "error": "admin secret required"})
                leads = store.list()
                if path.endswith(".csv"):
                    return self._send(200, leads_to_csv(leads).encode(),
                                      "text/csv; charset=utf-8")
                return self._json(200, {"ok": True, "leads": [
                    {"id": l.id, "name": l.name, "contact": l.contact,
                     "service": l.service, "budget": l.budget,
                     "message": l.message, "created_at": l.created_at}
                    for l in leads]})
            return self._json(404, {"ok": False, "error": "not found"})

        def do_POST(self):
            if urllib.parse.urlparse(self.path).path != "/webhook/leads":
                return self._json(404, {"ok": False, "error": "not found"})
            if not check_secret(self.headers.get("X-Webhook-Secret"), secret):
                return self._json(401, {"ok": False, "error": "bad webhook secret"})
            if not limiter.allow(self.client_address[0]):
                return self._json(429, {"ok": False, "error": "rate limited"})
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > MAX_BODY:
                return self._json(413, {"ok": False, "error": "bad body size"})
            raw = self.rfile.read(length)
            try:
                if "application/json" in (self.headers.get("Content-Type") or ""):
                    data = json.loads(raw)
                else:
                    data = {k: v[0] for k, v in
                            urllib.parse.parse_qs(raw.decode()).items()}
                result = process_lead(data, store, notify=notify, sheet=sheet)
            except (ValueError, json.JSONDecodeError) as exc:
                return self._json(400, {"ok": False, "error": str(exc)})
            return self._json(201 if not result["duplicate"] else 200, result)

    return Handler


def main() -> None:
    secret = os.environ.get("WEBHOOK_SECRET", "")
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    admin = os.environ.get("ADMIN_CHAT_ID", "")
    sheet_url = os.environ.get("SHEETS_WEBHOOK_URL", "")
    port = int(os.environ.get("PORT", "8080"))
    store = LeadStore(os.environ.get("DB_PATH", "leads.db"))
    form = Path(__file__).with_name("index.html")
    handler = make_handler(
        store, secret, RateLimiter(),
        notify=lambda text: send_telegram(text, token, admin),
        sheet=lambda lead: sync_sheet(lead, sheet_url),
        form_html=form.read_text(encoding="utf-8") if form.exists() else "",
    )
    if not secret:
        print("WARNING: WEBHOOK_SECRET not set; webhook is open (demo mode).")
    print(f"Lead automation demo on http://0.0.0.0:{port}")
    ThreadingHTTPServer(("0.0.0.0", port), handler).serve_forever()


if __name__ == "__main__":
    main()
