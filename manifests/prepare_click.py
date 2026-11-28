"""Refresh the four Click candidates and their linked issue prompts using GitHub."""

import argparse
import calendar
import datetime as dt
import json
import subprocess
from pathlib import Path


REPO = "pallets/click"
# Each link was checked against the pull request's closing issues.
PAIRS = [(3578, 1272), (3653, 3572), (3678, 2819), (3902, 3362)]


def api(path):
    result = subprocess.check_output(
        ["gh", "api", f"repos/{REPO}{path}"], encoding="utf-8"
    )
    return json.loads(result)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--as-of", type=dt.date.fromisoformat, required=True)
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    cutoff_month = args.as_of.month - 6
    year = args.as_of.year - (cutoff_month <= 0)
    month = (cutoff_month - 1) % 12 + 1
    cutoff = dt.date(year, month, min(args.as_of.day, calendar.monthrange(year, month)[1]))
    repo = api("")
    if repo["stargazers_count"] < 500:
        raise SystemExit("Repository has fewer than 500 stars.")
    rows = []
    for pr_id, issue_id in PAIRS:
        pr = api(f"/pulls/{pr_id}")
        merged = pr["merged_at"]
        if not merged or not cutoff <= dt.date.fromisoformat(merged[:10]) <= args.as_of:
            raise SystemExit(f"PR {pr_id} is outside the selection window.")
        issue = api(f"/issues/{issue_id}")
        if "pull_request" in issue or not issue["body"]:
            raise SystemExit(f"Missing original issue body for {issue_id}")
        commit = api(f"/commits/{pr['merge_commit_sha']}")
        paths = [f["filename"] for f in commit["files"]]
        # A merge diff from GitHub is relative to its first parent. Also check
        # locally when preparing the hidden test patch.
        tests = sorted(path for path in paths if path.startswith("tests/"))
        if not tests or not any(path.startswith("src/click/") for path in paths):
            raise SystemExit(f"Expected production and test changes in PR {pr_id}.")
        rows.append({
            "instance_id": f"click-{pr_id}", "repo": REPO, "repo_url": repo["html_url"],
            "pr_url": pr["html_url"], "issue_url": issue["html_url"], "merged_at": merged,
            "base_commit": commit["parents"][0]["sha"], "merge_commit": commit["sha"],
            "problem_statement": issue["title"] + "\n\n" + issue["body"],
            "test_paths": tests,
        })
    payload = {"registration_status": "candidate; course sheet unverified",
               "as_of": args.as_of.isoformat(), "repo_url": repo["html_url"],
               "stars_at_fetch": repo["stargazers_count"], "instances": rows}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")


if __name__ == "__main__":
    main()
