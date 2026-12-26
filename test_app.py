import unittest

from app import (Lead, LeadStore, RateLimiter, check_secret,
                 format_telegram_message, leads_to_csv, process_lead,
                 validate_lead)

GOOD = {"name": "Alex", "contact": "@alex_dev",
        "service": "Telegram order bot", "budget": "220 USDT",
        "message": "I need an order bot for my shop."}


class ValidationTests(unittest.TestCase):
    def test_valid_lead(self):
        lead = validate_lead(GOOD)
        self.assertEqual(lead.name, "Alex")

    def test_email_and_phone_contacts(self):
        for contact in ("alex@example.com", "+1 555 123 4567"):
            self.assertEqual(validate_lead({**GOOD, "contact": contact}).contact, contact)

    def test_bad_contact_rejected(self):
        with self.assertRaises(ValueError):
            validate_lead({**GOOD, "contact": "not a contact!!"})

    def test_honeypot_rejected(self):
        with self.assertRaises(ValueError):
            validate_lead({**GOOD, "website": "http://spam.example"})

    def test_length_caps(self):
        with self.assertRaises(ValueError):
            validate_lead({**GOOD, "message": "x" * 2001})


class SecurityTests(unittest.TestCase):
    def test_secret_check(self):
        self.assertTrue(check_secret("s3cret", "s3cret"))
        self.assertFalse(check_secret("wrong", "s3cret"))
        self.assertFalse(check_secret(None, "s3cret"))

    def test_rate_limiter(self):
        limiter = RateLimiter(limit=2, window=60)
        self.assertTrue(limiter.allow("1.2.3.4", now=100))
        self.assertTrue(limiter.allow("1.2.3.4", now=101))
        self.assertFalse(limiter.allow("1.2.3.4", now=102))
        self.assertTrue(limiter.allow("1.2.3.4", now=200))


class FlowTests(unittest.TestCase):
    def setUp(self):
        self.store = LeadStore(":memory:")

    def test_process_notifies_once_and_dedupes(self):
        sent = []
        first = process_lead(GOOD, self.store,
                             notify=lambda text: sent.append(text) or True)
        second = process_lead(GOOD, self.store,
                              notify=lambda text: sent.append(text) or True)
        self.assertFalse(first["duplicate"])
        self.assertTrue(first["telegram_notified"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(sent), 1)

    def test_notification_format(self):
        lead, _ = self.store.add(validate_lead(GOOD))
        text = format_telegram_message(lead)
        self.assertIn("New lead", text)
        self.assertIn("@alex_dev", text)
        self.assertIn("220 USDT", text)

    def test_csv_export_neutralizes_formulas(self):
        evil = Lead("=cmd", "@alex_dev", "=2+2 please help", id=1, created_at=1)
        csv_text = leads_to_csv([evil])
        self.assertIn("'=cmd", csv_text)
        self.assertIn("'=2+2", csv_text)

    def test_sheet_sync_optional(self):
        result = process_lead(GOOD, self.store, sheet=lambda lead: True)
        self.assertTrue(result["sheet_synced"])


if __name__ == "__main__":
    unittest.main()
