import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.release_gate import (AUTO, REVIEW, changed_paths, check_reviewer_rule, decide,
                                  find_baseline, is_ancestor, parse_ai_reply)

BASE = "a" * 40
AI_AUTO = json.dumps({"decision": "auto", "reason": "Only a button label changed."})
AI_REVIEW = json.dumps({"decision": "review", "reason": "The Sevan fee drops by 20%."})


class DecisionRules(unittest.TestCase):
    def test_ui_only_change_follows_valid_ai_answer(self):
        final = decide(BASE, ["frontend/app.js"], AI_AUTO)
        self.assertEqual((final["decision"], final["decided_by"]), (AUTO, "ai"))
        final = decide(BASE, ["frontend/app.js"], AI_REVIEW)
        self.assertEqual((final["decision"], final["decided_by"]), (REVIEW, "ai"))

    def test_mixed_ui_and_sql_patch_ignores_simulated_auto(self):
        final = decide(BASE, ["db/002_bonus.sql", "frontend/app.js"], AI_AUTO)
        self.assertEqual((final["decision"], final["decided_by"]), (REVIEW, "code"))
        self.assertIn("db/002_bonus.sql", final["reason"])

    def test_every_non_ui_path_needs_a_person(self):
        for path in ("api/plans.py", "db/001_plans.sql", "tests/test_catalog.py",
                     ".github/workflows/release.yml", "app.py", "frontend/sevan.svg",
                     "scripts/release_gate.py", "README.md"):
            with self.subTest(path=path):
                self.assertEqual(decide(BASE, [path], AI_AUTO)["decision"], REVIEW)

    def test_missing_baseline_needs_review_even_with_auto(self):
        final = decide(None, ["frontend/style.css"], AI_AUTO)
        self.assertEqual((final["decision"], final["decided_by"]), (REVIEW, "code"))

    def test_empty_change_needs_review(self):
        self.assertEqual(decide(BASE, [], AI_AUTO)["decision"], REVIEW)

    def test_missing_or_invalid_ai_answer_needs_review(self):
        for reply in (None, "", "   ", "timeout", "[]", '"auto"',
                      '{"decision": "auto"}',
                      '{"decision": "auto", "reason": ""}',
                      '{"decision": "auto", "reason": "   "}',
                      '{"decision": "auto", "reason": 5}',
                      '{"decision": "AUTO", "reason": "ok"}',
                      '{"decision": "ship", "reason": "ok"}',
                      '{"decision": "github-pages", "reason": "ok"}'):
            with self.subTest(reply=reply):
                self.assertIsNone(parse_ai_reply(reply))
                final = decide(BASE, ["frontend/index.html"], reply)
                self.assertEqual((final["decision"], final["decided_by"]), (REVIEW, "code"))


class ChangedPaths(unittest.TestCase):
    """Real git repositories, so renames and deletions are checked as git reports them."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        self.git("init", "-q")
        self.write("frontend/app.js", "label = 'View details';\n")
        self.write("frontend/style.css", "body {}\n")
        self.write("db/001_plans.sql", "CREATE TABLE plans (id TEXT);\n")
        self.write("api/plans.py", "def get_plans(): pass\n")
        self.base = self.commit("published")

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                               "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args],
                              cwd=self.repo, check=True, capture_output=True, text=True).stdout

    def write(self, path, text):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD").strip()

    def paths(self, head):
        return changed_paths(self.base, head, cwd=self.repo)

    def test_ui_only_patch(self):
        self.write("frontend/app.js", "label = 'See details';\n")
        head = self.commit("label")
        self.assertEqual(self.paths(head), ["frontend/app.js"])
        self.assertEqual(decide(self.base, self.paths(head), AI_AUTO)["decision"], AUTO)

    def test_mixed_ui_and_sql_patch(self):
        self.write("frontend/app.js", "label = 'See details';\n")
        self.write("db/002_bonus.sql", "UPDATE plans SET id = id;\n")
        head = self.commit("mixed")
        self.assertEqual(self.paths(head), ["db/002_bonus.sql", "frontend/app.js"])
        self.assertEqual(decide(self.base, self.paths(head), AI_AUTO)["decision"], REVIEW)

    def test_rename_reports_both_sides(self):
        self.git("mv", "frontend/app.js", "frontend/main.js")
        head = self.commit("rename")
        self.assertEqual(self.paths(head), ["frontend/app.js", "frontend/main.js"])
        self.assertEqual(decide(self.base, self.paths(head), AI_AUTO)["decision"], REVIEW)

    def test_rename_into_ui_name_still_reports_source(self):
        self.git("rm", "-q", "frontend/style.css")
        self.git("mv", "db/001_plans.sql", "frontend/style.css")
        head = self.commit("move sql into ui name")
        self.assertIn("db/001_plans.sql", self.paths(head))
        self.assertEqual(decide(self.base, self.paths(head), AI_AUTO)["decision"], REVIEW)

    def test_deletion_is_reported(self):
        self.git("rm", "-q", "api/plans.py")
        head = self.commit("delete api")
        self.assertEqual(self.paths(head), ["api/plans.py"])
        self.assertEqual(decide(self.base, self.paths(head), AI_AUTO)["decision"], REVIEW)

    def test_unpublished_migration_stays_in_later_comparisons(self):
        self.write("db/002_bonus.sql", "UPDATE plans SET id = id;\n")
        self.commit("migration, rejected and never published")
        self.write("frontend/app.js", "label = 'See details';\n")
        head = self.commit("later UI-only commit")
        self.assertIn("db/002_bonus.sql", self.paths(head))
        self.assertEqual(decide(self.base, self.paths(head), AI_AUTO)["decision"], REVIEW)

    def test_ancestry(self):
        self.write("frontend/app.js", "x\n")
        child = self.commit("child")
        self.assertTrue(is_ancestor(self.base, child, cwd=self.repo))
        self.assertFalse(is_ancestor(child, self.base, cwd=self.repo))
        self.assertFalse(is_ancestor("b" * 40, child, cwd=self.repo))


def run(run_id, sha, event="push", branch="main"):
    return {"id": run_id, "head_sha": sha, "event": event, "head_branch": branch}


class Baseline(unittest.TestCase):
    def fake_fetch(self, runs, published):
        def fetch(url):
            if "/jobs" in url:
                run_id = int(url.split("/runs/")[1].split("/")[0])
                jobs = [{"name": "Test and build", "conclusion": "success"},
                        {"name": "Release decision", "conclusion": "success"},
                        {"name": "Publish catalog",
                         "conclusion": "success" if run_id in published else "skipped"}]
                return {"jobs": jobs}
            return {"workflow_runs": runs}
        return fetch

    def test_newest_run_that_actually_published(self):
        runs = [run(30, "c" * 40), run(20, "b" * 40), run(10, "a" * 40)]
        sha, run_id, _ = find_baseline(self.fake_fetch(runs, {20, 10}), "o/r", 99, lambda s: True)
        self.assertEqual((sha, run_id), ("b" * 40, 20))

    def test_current_run_is_ignored(self):
        runs = [run(30, "c" * 40), run(20, "b" * 40)]
        sha, _, _ = find_baseline(self.fake_fetch(runs, {30, 20}), "o/r", 30, lambda s: True)
        self.assertEqual(sha, "b" * 40)

    def test_no_published_run_means_no_baseline(self):
        runs = [run(30, "c" * 40), run(20, "b" * 40)]
        sha, _, note = find_baseline(self.fake_fetch(runs, set()), "o/r", 99, lambda s: True)
        self.assertIsNone(sha)
        self.assertIn("No earlier run", note)
        self.assertEqual(decide(sha, ["frontend/app.js"], AI_AUTO)["decision"], REVIEW)

    def test_untrusted_baseline_is_rejected(self):
        runs = [run(20, "b" * 40)]
        sha, run_id, _ = find_baseline(self.fake_fetch(runs, {20}), "o/r", 99, lambda s: False)
        self.assertIsNone(sha)
        self.assertEqual(run_id, 20)

    def test_pull_request_runs_are_ignored(self):
        runs = [run(30, "c" * 40, event="pull_request", branch="feature"), run(20, "b" * 40)]
        sha, _, _ = find_baseline(self.fake_fetch(runs, {30, 20}), "o/r", 99, lambda s: True)
        self.assertEqual(sha, "b" * 40)


def environment(reviewers=("gayane778",), bypass=False, name="review-required"):
    rules = [{"type": "branch_policy"}]
    if reviewers is not None:
        rules.insert(0, {"type": "required_reviewers", "prevent_self_review": False,
                         "reviewers": [{"type": "User", "reviewer": {"login": r}} for r in reviewers]})
    return {"name": name, "can_admins_bypass": bypass, "protection_rules": rules}


class ReviewerRule(unittest.TestCase):
    def test_configured_rule_passes(self):
        ok, message = check_reviewer_rule(environment())
        self.assertTrue(ok)
        self.assertIn("gayane778", message)

    def test_broken_or_missing_rule_stops_the_release(self):
        for env in (environment(reviewers=None), environment(reviewers=()),
                    environment(bypass=True), environment(name="github-pages"),
                    {"message": "Not Found"}, None, []):
            with self.subTest(env=env):
                self.assertFalse(check_reviewer_rule(env)[0])


class WorkflowContract(unittest.TestCase):
    """The gate finds its baseline by job name and must only use fixed environment names."""

    def setUp(self):
        workflow = Path(__file__).resolve().parents[1] / ".github/workflows/release.yml"
        self.text = workflow.read_text(encoding="utf-8")

    def test_publish_job_name_matches_the_baseline_search(self):
        from scripts.release_gate import PUBLISH_JOB
        self.assertIn(f"name: {PUBLISH_JOB}\n", self.text)

    def test_environment_is_one_of_two_fixed_names(self):
        self.assertIn("name: ${{ needs.decision.outputs.decision == 'auto' && 'github-pages' "
                      "|| 'review-required' }}", self.text)
        self.assertNotIn("environment: ${{", self.text)

    def test_only_the_publish_job_can_write_pages(self):
        before_publish, publish = self.text.split("\n  publish:\n")
        self.assertNotIn("pages: write", before_publish)
        self.assertNotIn("id-token: write", before_publish)
        self.assertIn("pages: write", publish)
        self.assertIn("id-token: write", publish)


if __name__ == "__main__":
    unittest.main()
