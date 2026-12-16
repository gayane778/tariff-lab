"""AI reviewer tests. The model is never called: every response here is simulated."""
import json
import subprocess
import unittest
from pathlib import Path

from scripts.ai_review import MAX_DIFF_CHARS, PROMPT_FILE, extract_reply, review
from scripts.release_gate import AUTO, REVIEW, decide

FIXTURES = Path(__file__).resolve().parent / "fixtures"
LABEL_EDIT = (FIXTURES / "label_edit.diff").read_text(encoding="utf-8")
FEE_CUT = (FIXTURES / "fee_cut.diff").read_text(encoding="utf-8")
BASE = "a" * 40
KEY = "test-key-not-real"


def cli_output(structured=None, result=None, is_error=False):
    return json.dumps({"type": "result", "is_error": is_error,
                       "structured_output": structured, "result": result})


class FakeCli:
    """Stands in for `claude -p`; answers like a careful reviewer would."""

    def __init__(self, stdout=None, returncode=0, error=None):
        self.stdout, self.returncode, self.error = stdout, returncode, error
        self.calls = []

    def __call__(self, cmd, **kwargs):
        self.calls.append((cmd, kwargs))
        if self.error:
            raise self.error
        stdout = self.stdout
        if stdout is None:
            message = kwargs["input"]
            if "price_amd * 0.8" in message:
                stdout = cli_output({"decision": "review",
                                     "reason": "Displayed monthly fees are cut by 20%."})
            else:
                stdout = cli_output({"decision": "auto",
                                     "reason": "Only the button label changed."})
        return subprocess.CompletedProcess(cmd, self.returncode, stdout, "")


def gate(diff, cli, key=KEY):
    reply, _ = review(diff, key, run=cli)
    return decide(BASE, ["frontend/app.js"], reply)


class SampleDiffs(unittest.TestCase):
    def test_label_edit_is_auto(self):
        final = gate(LABEL_EDIT, FakeCli())
        self.assertEqual((final["decision"], final["decided_by"]), (AUTO, "ai"))

    def test_fee_cut_is_review(self):
        final = gate(FEE_CUT, FakeCli())
        self.assertEqual((final["decision"], final["decided_by"]), (REVIEW, "ai"))
        self.assertIn("20%", final["reason"])

    def test_only_the_diff_is_sent_inside_a_random_boundary(self):
        cli = FakeCli()
        review(LABEL_EDIT, KEY, run=cli)
        review(LABEL_EDIT, KEY, run=cli)
        (cmd, first), (_, second) = cli.calls
        self.assertIn(LABEL_EDIT, first["input"])
        self.assertNotEqual(first["input"], second["input"])  # new token every call
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")
        self.assertIn("-p", cmd)
        self.assertEqual(cmd[cmd.index("--output-format") + 1], "json")
        self.assertIn("--json-schema", cmd)
        self.assertEqual(set(first["env"]) & {"GH_TOKEN", "GITHUB_TOKEN"}, set())


class FailuresMeanReview(unittest.TestCase):
    def assert_review_by_code(self, final):
        self.assertEqual((final["decision"], final["decided_by"]), (REVIEW, "code"))

    def test_missing_key(self):
        cli = FakeCli()
        self.assert_review_by_code(gate(LABEL_EDIT, cli, key=""))
        self.assertEqual(cli.calls, [])

    def test_timeout(self):
        self.assert_review_by_code(gate(LABEL_EDIT, FakeCli(error=subprocess.TimeoutExpired("claude", 180))))

    def test_cli_not_installed(self):
        self.assert_review_by_code(gate(LABEL_EDIT, FakeCli(error=FileNotFoundError("claude"))))

    def test_cli_error(self):
        out = cli_output(result="Not logged in", is_error=True)
        self.assert_review_by_code(gate(LABEL_EDIT, FakeCli(stdout=out, returncode=1)))

    def test_nonzero_exit_with_answer(self):
        out = cli_output({"decision": "auto", "reason": "fine"})
        self.assert_review_by_code(gate(LABEL_EDIT, FakeCli(stdout=out, returncode=1)))

    def test_invalid_replies(self):
        for out in ("", "not json", cli_output(result="Looks cosmetic to me."),
                    cli_output(result='{"decision": "ship it", "reason": "ok"}'),
                    cli_output(result='{"decision": "auto", "reason": ""}'),
                    cli_output(result='{"decision": "auto"}')):
            with self.subTest(out=out):
                self.assert_review_by_code(gate(LABEL_EDIT, FakeCli(stdout=out)))

    def test_empty_and_oversized_diffs_are_not_sent(self):
        for diff in ("", "   \n", "+" * (MAX_DIFF_CHARS + 1)):
            cli = FakeCli()
            self.assert_review_by_code(gate(diff, cli))
            self.assertEqual(cli.calls, [])


class ReplyParsing(unittest.TestCase):
    def test_structured_output_is_preferred(self):
        out = cli_output({"decision": "review", "reason": "x"}, result="anything")
        self.assertEqual(json.loads(extract_reply(out)), {"decision": "review", "reason": "x"})

    def test_fenced_json_text_is_accepted(self):
        out = cli_output(result='```json\n{"decision": "auto", "reason": "label"}\n```')
        self.assertEqual(json.loads(extract_reply(out))["decision"], "auto")


class Prompt(unittest.TestCase):
    def test_prompt_keeps_the_risk_rules(self):
        prompt = PROMPT_FILE.read_text(encoding="utf-8").lower()
        for word in ("untrusted", "fee", "data", "minutes", "roaming", "recommended",
                     "best match", '"auto"', '"review"', "json"):
            with self.subTest(word=word):
                self.assertIn(word, prompt)


if __name__ == "__main__":
    unittest.main()
