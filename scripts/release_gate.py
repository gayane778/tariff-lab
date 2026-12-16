"""Release gate: decide whether a push to main may publish without a person.

The rules live here, in code. The model is only asked about UI-only changes,
and its answer can only be accepted when every rule below has already passed.

  * no trustworthy published baseline      -> review (code)
  * any change outside the three UI files  -> review (code)
  * UI-only change, no valid AI answer      -> review (code)
  * UI-only change, valid AI answer         -> auto or review (AI)

Usage in the workflow:
  python3 scripts/release_gate.py check-reviewer  # stop if review-required lost its reviewer
  python3 scripts/release_gate.py compare   # find baseline, list changed paths
  python3 scripts/release_gate.py decide    # apply the rules, write outputs
"""
import argparse
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

UI_FILES = ("frontend/index.html", "frontend/style.css", "frontend/app.js")
WORKFLOW_FILE = "release.yml"
PUBLISH_JOB = "Publish catalog"
AUTO, REVIEW = "auto", "review"
API = "https://api.github.com"
MAX_PAGES = 5


# ---------------------------------------------------------------- rules

def blocked_paths(paths):
    """Changed paths that always need a person: everything except the UI files."""
    return sorted(path for path in paths if path not in UI_FILES)


def parse_ai_reply(text):
    """Return (decision, reason) from the model's JSON, or None if it cannot be trusted."""
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    decision, reason = data.get("decision"), data.get("reason")
    if decision not in (AUTO, REVIEW):
        return None
    if not isinstance(reason, str) or not reason.strip():
        return None
    return decision, reason.strip()


def result(decision, decided_by, reason):
    return {"decision": decision, "decided_by": decided_by, "reason": reason}


def decide(baseline, paths, ai_reply=None):
    """Final decision. Code rules first; the AI is consulted only for UI-only changes."""
    if not baseline:
        return result(REVIEW, "code", "No trustworthy published baseline to compare with.")
    if not paths:
        return result(REVIEW, "code", "No file changes since the published commit; nothing to confirm.")
    blocked = blocked_paths(paths)
    if blocked:
        return result(REVIEW, "code", "Changes outside the UI files need a person: " + ", ".join(blocked))
    parsed = parse_ai_reply(ai_reply)
    if parsed is None:
        return result(REVIEW, "code", "UI-only change, but no valid AI answer is available.")
    decision, reason = parsed
    return result(decision, "ai", reason)


# ---------------------------------------------------------------- git

def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout


def is_ancestor(base, head, cwd=None):
    """True if base is a commit we have and head descends from it."""
    done = subprocess.run(["git", "merge-base", "--is-ancestor", base, head],
                          cwd=cwd, capture_output=True)
    return done.returncode == 0


def changed_paths(base, head, cwd=None):
    """Every path added, modified or deleted between two commits.

    --no-renames reports a rename as a deletion plus an addition, so both the
    old and the new name are checked against the rules.
    """
    out = git("diff", "--no-renames", "--name-only", "-z", base, head, cwd=cwd)
    return sorted({path for path in out.split("\0") if path})


def ui_diff(base, head, cwd=None):
    return git("diff", "--no-renames", base, head, "--", *UI_FILES, cwd=cwd)


# ---------------------------------------------------------------- run history

def find_baseline(fetch, repo, current_run_id, trusted):
    """Head commit of the newest main push whose Publish catalog job succeeded.

    fetch(url) returns parsed JSON; trusted(sha) checks the commit locally.
    Returns (sha or None, run id or None, note).
    """
    runs_url = (f"{API}/repos/{repo}/actions/workflows/{WORKFLOW_FILE}/runs"
                f"?branch=main&event=push&status=success&per_page=100")
    for page in range(1, MAX_PAGES + 1):
        runs = fetch(f"{runs_url}&page={page}")["workflow_runs"]
        for run in runs:
            if str(run["id"]) == str(current_run_id):
                continue
            if run.get("event") != "push" or run.get("head_branch") != "main":
                continue
            jobs = fetch(f"{API}/repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100")["jobs"]
            if not any(job["name"] == PUBLISH_JOB and job["conclusion"] == "success" for job in jobs):
                continue  # tests passed, but nothing was published by this run
            sha = run["head_sha"]
            if not trusted(sha):
                return None, run["id"], (f"Last published commit {sha[:7]} (run {run['id']}) "
                                         "is missing or not an ancestor of the candidate.")
            return sha, run["id"], f"Published by run {run['id']}."
        if len(runs) < 100:
            break
    return None, None, "No earlier run on main has published the catalog."


def github_fetch(token):
    def fetch(url):
        request = urllib.request.Request(url, headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "tariff-lab-release-gate",
        })
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    return fetch


# ---------------------------------------------------------------- reviewer rule

REVIEW_ENVIRONMENT = "review-required"


def check_reviewer_rule(environment):
    """Return (ok, message) for the review-required environment as GitHub reports it."""
    if not isinstance(environment, dict) or environment.get("name") != REVIEW_ENVIRONMENT:
        return False, f"Environment {REVIEW_ENVIRONMENT} was not returned by GitHub."
    rules = environment.get("protection_rules") or []
    reviewers = [entry.get("reviewer", {}).get("login") or entry.get("reviewer", {}).get("slug")
                 for rule in rules if rule.get("type") == "required_reviewers"
                 for entry in rule.get("reviewers") or []]
    reviewers = [name for name in reviewers if name]
    if not reviewers:
        return False, f"{REVIEW_ENVIRONMENT} has no required reviewer."
    if environment.get("can_admins_bypass", True):
        return False, f"{REVIEW_ENVIRONMENT} lets administrators bypass the reviewer."
    return True, f"{REVIEW_ENVIRONMENT} requires approval by: {', '.join(reviewers)}."


def cmd_check_reviewer():
    try:
        environment = github_fetch(os.environ["GH_TOKEN"])(
            f"{API}/repos/{os.environ['GITHUB_REPOSITORY']}/environments/{REVIEW_ENVIRONMENT}")
        ok, message = check_reviewer_rule(environment)
    except Exception as error:
        ok, message = False, f"Could not read the {REVIEW_ENVIRONMENT} environment: {error}"
    print(message if ok else f"::error::{message} Release stopped.")
    return 0 if ok else 1


# ---------------------------------------------------------------- workflow I/O

def one_line(text, limit=500):
    return " ".join(str(text).split())[:limit]


def write_outputs(values):
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as out:
        for key, value in values.items():
            out.write(f"{key}={one_line(value)}\n")


def write_summary(state, final):
    def safe(text):
        return one_line(text, 1000).replace("<", "&lt;").replace(">", "&gt;").replace("|", "\\|")

    paths = state.get("paths") or []
    lines = [
        "## Release decision",
        "",
        "| | |",
        "|---|---|",
        f"| Published baseline | `{state.get('baseline') or 'none'}` |",
        f"| Candidate | `{state.get('candidate')}` |",
        f"| Decision | **{final['decision']}** |",
        f"| Decided by | {final['decided_by']} |",
        f"| Reason | {safe(final['reason'])} |",
        f"| Baseline note | {safe(state.get('note', ''))} |",
        f"| AI reviewer | {safe(state.get('ai_note') or 'not consulted')} |",
        "",
        f"### Changed paths ({len(paths)})",
        "",
    ]
    lines += [f"- `{path}`{'' if path in UI_FILES else ' (needs a person)'}" for path in paths] or ["- none"]
    text = "\n".join(lines) + "\n"
    print(text)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as out:
            out.write(text)


def gate_dir():
    return Path(os.environ.get("GATE_DIR") or Path(os.environ.get("RUNNER_TEMP", ".")) / "gate")


def cmd_compare():
    directory = gate_dir()
    directory.mkdir(parents=True, exist_ok=True)
    candidate = os.environ.get("GITHUB_SHA") or git("rev-parse", "HEAD").strip()
    state = {"candidate": candidate, "baseline": None, "paths": [], "note": ""}
    try:
        baseline, run_id, note = find_baseline(
            github_fetch(os.environ["GH_TOKEN"]),
            os.environ["GITHUB_REPOSITORY"],
            os.environ.get("GITHUB_RUN_ID", ""),
            lambda sha: is_ancestor(sha, candidate),
        )
        state.update(baseline=baseline, baseline_run=run_id, note=note)
        if baseline:
            state["paths"] = changed_paths(baseline, candidate)
    except Exception as error:  # any doubt about the baseline means review
        state.update(baseline=None, paths=[], note=f"Could not read the run history: {error}")

    eligible = bool(state["baseline"] and state["paths"] and not blocked_paths(state["paths"]))
    if eligible:
        (directory / "ui.diff").write_text(ui_diff(state["baseline"], candidate), encoding="utf-8")
    state["ai_eligible"] = eligible
    (directory / "compare.json").write_text(json.dumps(state, indent=2), encoding="utf-8")
    write_outputs({"ai_eligible": str(eligible).lower(),
                   "baseline": state["baseline"] or "", "candidate": candidate})
    print(json.dumps(state, indent=2))


def cmd_decide():
    directory = gate_dir()
    try:
        state = json.loads((directory / "compare.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        state = {"candidate": os.environ.get("GITHUB_SHA", ""), "baseline": None,
                 "paths": [], "note": f"Comparison result unavailable: {error}"}
    reply_file, note_file = directory / "ai_reply.json", directory / "ai_note.txt"
    reply = reply_file.read_text(encoding="utf-8") if reply_file.is_file() else None
    if note_file.is_file():
        state["ai_note"] = note_file.read_text(encoding="utf-8")
    final = decide(state.get("baseline"), state.get("paths") or [], reply)
    write_outputs(final)
    write_summary(state, final)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["check-reviewer", "compare", "decide"])
    args = parser.parse_args(argv)
    return {"check-reviewer": cmd_check_reviewer, "compare": cmd_compare,
            "decide": cmd_decide}[args.command]()


if __name__ == "__main__":
    sys.exit(main())
