from __future__ import annotations

import base64
import json
import os
import unittest

from halden_harness.webhook import (
    WebhookVerificationError, logical_event_key, sign_webhook, verify_standard_webhook,
)

SECRET = "whsec_" + base64.b64encode(b"0123456789abcdef0123456789abcdef").decode()


class WebhookTests(unittest.TestCase):
    def setUp(self):
        self.body = json.dumps({"type": "approval.decided", "timestamp": "2026-12-14T10:00:00Z",
                                "data": {"approval_id": "ap_1", "subject": "t1", "amount": 412,
                                         "decision": "approved", "by": "tomas"}})
        self.now = 1_800_000_000
        self.wid = "wh_test_1"
        self.ts = str(self.now)

    def headers(self, secret=SECRET, wid=None, ts=None, sig=None):
        wid = wid or self.wid
        ts = ts or self.ts
        sig = sig or sign_webhook(secret, wid, ts, self.body)
        return {"webhook-id": wid, "webhook-timestamp": ts, "webhook-signature": sig}

    def test_valid_signature(self):
        wid = verify_standard_webhook(SECRET, self.headers(), self.body, now=self.now)
        self.assertEqual(wid, "wh_test_1")

    def test_multiple_signature_versions_accepts_one_valid(self):
        h = self.headers()
        h["webhook-signature"] = "v1,AAAA " + h["webhook-signature"]
        self.assertEqual(verify_standard_webhook(SECRET, h, self.body, now=self.now), "wh_test_1")

    def test_invalid_signature_rejected(self):
        h = self.headers(sig="v1,AAAA")
        with self.assertRaises(WebhookVerificationError):
            verify_standard_webhook(SECRET, h, self.body, now=self.now)

    def test_tampered_body_rejected(self):
        h = self.headers()
        with self.assertRaises(WebhookVerificationError):
            verify_standard_webhook(SECRET, h, self.body + " ", now=self.now)

    def test_old_timestamp_rejected(self):
        old_ts = str(self.now - 301)
        h = self.headers(ts=old_ts)
        with self.assertRaises(WebhookVerificationError):
            verify_standard_webhook(SECRET, h, self.body, now=self.now)

    def test_future_timestamp_rejected(self):
        fut_ts = str(self.now + 301)
        h = self.headers(ts=fut_ts)
        with self.assertRaises(WebhookVerificationError):
            verify_standard_webhook(SECRET, h, self.body, now=self.now)

    def test_missing_headers_rejected(self):
        with self.assertRaises(WebhookVerificationError):
            verify_standard_webhook(SECRET, {}, self.body, now=self.now)

    def test_logical_event_keys_dedupe_same_ids(self):
        e1 = {"type": "approval.decided", "data": {"approval_id": "ap_1", "decision": "approved"}}
        e2 = {"type": "approval.decided", "data": {"approval_id": "ap_1", "decision": "approved", "by": "tomas"}}
        self.assertEqual(logical_event_key(e1), logical_event_key(e2))
        r1 = {"type": "refund.settled", "data": {"refund_id": "rf_1", "status": "settled"}}
        r2 = {"type": "refund.settled", "data": {"refund_id": "rf_1", "status": "settled", "amount": 10}}
        self.assertEqual(logical_event_key(r1), logical_event_key(r2))


if __name__ == "__main__":
    unittest.main()
