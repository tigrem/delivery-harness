from __future__ import annotations

import json
import unittest

from halden_harness.analysis import extract_ticket
from halden_harness.desk import _merge_ticket, _structure_summary


class ExtractTicketTests(unittest.TestCase):
    def test_data_ticket_text(self):
        t = extract_ticket({"data": {"ticket": {"ticket_id": "T1", "text": "hello"}}})
        self.assertEqual(t["text"], "hello")
        self.assertEqual(t["ticket_id"], "T1")

    def test_result_message_string(self):
        # Conservative default: a lone message under a generic wrapper may be an error.
        self.assertEqual(extract_ticket({"result": {"message": "something failed"}})["text"], "")
        # In the helpdesk context the caller opts in.
        self.assertEqual(
            extract_ticket({"result": {"message": "hello"}}, allow_message_wrapper=True)["text"],
            "hello",
        )

    def test_message_dict_body(self):
        self.assertEqual(extract_ticket({"message": {"body": "hello"}})["text"], "hello")

    def test_messages_list(self):
        self.assertEqual(
            extract_ticket({"messages": [{"body": "hello"}, {"body": "later"}]})["text"],
            "hello",
        )
        self.assertEqual(
            extract_ticket({"ticket": {"messages": [{"text": "nested hello"}]}})["text"],
            "nested hello",
        )

    def test_existing_nested_envelope(self):
        self.assertEqual(extract_ticket({"result": {"ticket": {"text": "hello"}}})["text"], "hello")

    def test_plain_string_is_body(self):
        self.assertEqual(extract_ticket("hello")["text"], "hello")

    def test_empty_and_malformed(self):
        for payload in ({}, {"ticket": None}, {"data": "error"}, {"messages": []},
                        {"text": ""}, {"message": None}):
            self.assertEqual(extract_ticket(payload)["text"], "", payload)


class MergeTicketTests(unittest.TestCase):
    def test_payload_text_is_preserved(self):
        merged = _merge_ticket({"text": "customer words"},
                               {"result": {"message": "helpdesk words"}})
        self.assertEqual(merged["text"], "customer words")

    def test_helpdesk_text_fills_missing(self):
        merged = _merge_ticket({"ticket_id": "T1"}, {"result": {"message": "helpdesk words"}})
        self.assertEqual(merged["text"], "helpdesk words")

    def test_plain_string_result_is_merged(self):
        merged = _merge_ticket({"ticket_id": "T1"}, "plain customer text")
        self.assertEqual(merged["text"], "plain customer text")


class StructureSummaryTests(unittest.TestCase):
    def test_keys_and_types_only_never_values(self):
        summary = _structure_summary(
            {"text": "CUSTOMER-SECRET", "nested": {"body": "ALSO-SECRET"},
             "items": [{"message": "THIRD-SECRET"}]}
        )
        dumped = json.dumps(summary)
        self.assertIn("nested", dumped)
        self.assertIn("items", dumped)
        for secret in ("CUSTOMER-SECRET", "ALSO-SECRET", "THIRD-SECRET"):
            self.assertNotIn(secret, dumped)


if __name__ == "__main__":
    unittest.main()
