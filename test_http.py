import http.client
import json
import threading
import unittest
from http.server import ThreadingHTTPServer

import app

SECRET, ADMIN = "w" * 32, "a" * 32
GOOD = {"name": "Alex", "contact": "@alex_dev", "message": "I need an order bot."}


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.store = app.LeadStore(":memory:")
        self.wake = threading.Event()
        handler = app.make_handler(self.store, SECRET, app.RateLimiter(limit=50),
                                   admin_secret=ADMIN, wake=self.wake)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        self.addCleanup(conn.close)
        if isinstance(body, dict):
            body = json.dumps(body)
        conn.request(method, path, body,
                     {"Content-Type": "application/json", **(headers or {})})
        response = conn.getresponse()
        return response.status, response.read()

    def test_form_works_when_secrets_are_set(self):
        self.assertEqual(self.request("POST", "/submit", GOOD)[0], 200)
        self.assertEqual(len(self.store.list()), 1)
        self.assertTrue(self.wake.is_set())

    def test_honeypot_looks_successful_but_stores_nothing(self):
        status, _ = self.request("POST", "/submit", {**GOOD, "website": "spam"})
        self.assertEqual((status, self.store.list()), (200, []))

    def test_webhook_needs_its_secret(self):
        self.assertEqual(self.request("POST", "/webhook/leads", GOOD)[0], 401)
        headers = {"X-Webhook-Secret": SECRET}
        self.assertEqual(self.request("POST", "/webhook/leads", GOOD, headers)[0], 201)

    def test_webhook_secret_cannot_read_leads(self):
        headers = {"X-Admin-Secret": SECRET}
        self.assertEqual(self.request("GET", "/admin/leads", headers=headers)[0], 401)

    def test_secret_guessing_is_limited(self):
        codes = [self.request("GET", "/admin/leads", headers={"X-Admin-Secret": "no"})[0]
                 for _ in range(6)]
        self.assertEqual(codes[-2:], [401, 429])

    def test_malformed_requests_get_an_answer(self):
        self.assertEqual(self.request("POST", "/submit", "{",)[0], 400)
        self.assertEqual(self.request("POST", "/submit", None,
                                      {"Content-Length": "abc"})[0], 400)
        self.assertEqual(self.request("GET", "/admin/leads",
                                      headers={"X-Admin-Secret": "\u00e9"})[0], 401)

    def test_export_includes_every_lead(self):
        for i in range(60):
            self.store.add(app.Lead("Alex", "@alex_dev", f"message {i}"))
        _, body = self.request("GET", "/admin/export.csv",
                               headers={"X-Admin-Secret": ADMIN})
        self.assertEqual(len(body.decode("utf-8-sig").splitlines()), 61)


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.store = app.LeadStore(":memory:")

    def test_failed_alert_is_retried_once(self):
        app.process_lead(GOOD, self.store, notify=lambda text: False)
        sent = []
        for _ in range(2):
            app.deliver_pending(self.store, lambda text: sent.append(text) or True)
        self.assertEqual(len(sent), 1)

    def test_same_message_is_new_again_after_a_day(self):
        lead = app.validate_lead(GOOD)
        self.assertTrue(self.store.add(lead, now=1000)[1])
        self.assertFalse(self.store.add(lead, now=2000)[1])
        self.assertTrue(self.store.add(lead, now=1000 + app.DEDUPE_SECONDS)[1])

    def test_concurrent_submissions(self):
        errors = []

        def work(worker):
            try:
                for i in range(50):
                    assert self.store.add(app.Lead("n", "@abc", f"{worker} {i}"))[1]
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
