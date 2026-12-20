import io
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from halden_harness.__main__ import main


class ReviewRulesCliTests(unittest.TestCase):
    def setUp(self):
        self.settings = SimpleNamespace(
            db_path="unused-test-db.sqlite3",
            workdir=None,
            git_remote="",
            config_errors=[],
        )
        self.patches = [
            patch("halden_harness.__main__.load_settings", return_value=self.settings),
            patch("halden_harness.__main__.Store"),
            patch("halden_harness.review.run_review_command", return_value=0),
        ]
        self.load_settings, self.store, self.command = [
            p.start() for p in self.patches
        ]

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()

    def _run(self, argv):
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(argv)
        return code, output.getvalue()

    def _approve_args(self):
        return ["--review", "approve", "--order", "test-order",
                "--reviewer", "test-reviewer"]

    def test_omitted_rules_passes_none(self):
        code, _ = self._run(self._approve_args())
        self.assertEqual(code, 0)
        self.assertIsNone(self.command.call_args.kwargs["rule_ids"])

    def test_valid_rules_are_parsed_and_stripped(self):
        code, _ = self._run(
            self._approve_args() + ["--rules", " rule-a , rule-b "]
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            self.command.call_args.kwargs["rule_ids"],
            ["rule-a", "rule-b"],
        )

    def test_invalid_rule_lists_are_rejected(self):
        invalid_values = (
            "", "rule-a,,rule-b", ",rule-a", "rule-a,",
            "   ", " , ", "rule-a,   ,rule-b",
        )
        for value in invalid_values:
            with self.subTest(value=repr(value)):
                self.command.reset_mock()
                code, output = self._run(
                    self._approve_args() + ["--rules", value]
                )
                self.assertEqual(code, 2)
                self.assertFalse(self.command.called)
                self.assertIn("--rules", output)


if __name__ == "__main__":
    unittest.main()
