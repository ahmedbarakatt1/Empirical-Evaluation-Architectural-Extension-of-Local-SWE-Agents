"""Tabulate one immutable attempt per task and arm. Only graded, complete arms get a Pass@1."""

import argparse
import csv
import json
import re
import statistics
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
ARMS = ("baseline-16k", "baseline-32k", "intervention-16k")


def load(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def mean(values):
    return round(statistics.mean(values), 3) if values else None


def csvfile(path, columns, rows):
    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, columns)
        writer.writeheader()
        writer.writerows(rows)


def signals(events):
    """These are review leads; faults printed by tests can also be the intended bug."""
    markers = [
        ("context_limit", r"(maximum context length|context.window exceeded|context_length_exceeded)"),
        ("malformed_tool_call", r"(invalid (?:tool.*arguments|json)|jsondecodeerror|tool call.*parse error)"),
        ("missing_dependency_or_symbol", r"(modulenotfounderror|cannot import name|attributeerror:)"),
        ("sandbox_error", r"(out of memory|permission denied|no space left on device)"),
    ]
    consecutive = []
    for index, event in enumerate(events, 1):
        kind = event.get("kind")
        if kind == "ActionEvent":
            signature = (event.get("tool_name"), json.dumps(event.get("action"), sort_keys=True))
            consecutive.append((signature, index))
            if len(consecutive) >= 3 and len({r[0] for r in consecutive[-3:]}) == 1:
                yield "repeated_action", [r[1] for r in consecutive[-3:]]
        if kind in {"ObservationEvent", "AgentErrorEvent", "ConversationErrorEvent", "UserRejectObservation"}:
            content = json.dumps(event.get("observation", event.get("error", event)), ensure_ascii=False)
            for label, pattern in markers:
                if re.search(pattern, content, re.IGNORECASE):
                    yield label, [index]


def measure(folder, arm, track, task_id):
    run = load(folder / "run.json")
    grade = load(folder / "grading" / "grade.json")
    metrics = load(folder / "metrics.json")
    trajectory = folder / "events.jsonl"
    events = [json.loads(line) for line in trajectory.read_text(encoding="utf-8").splitlines()
              if line.strip()] if trajectory.exists() else []
    actions = sum(e.get("kind") == "ActionEvent" for e in events)
    resolved = grade.get("resolved")
    if run and not events:
        resolved = None
    row = {"arm": arm, "track": track, "instance_id": task_id, "started": bool(run),
           "grade_status": grade.get("status", "ungraded" if run else "missing"),
           "resolved": resolved, "steps": actions if events else None,
           "prompt_tokens": metrics.get("prompt_tokens"), "completion_tokens": metrics.get("completion_tokens"),
           "wall_seconds": metrics.get("wall_seconds")}
    reasons = list(signals(events))
    if resolved is False and not reasons:
        if not (folder / "candidate.patch").read_bytes().strip():
            reasons.append(("no_candidate_patch", []))
        elif run.get("timed_out"):
            reasons.append(("wall_time_limit", []))
        else:
            reasons.append(("failed_tests_require_review", []))
    review = None
    if resolved is False or (run and resolved is None):
        refs = [f"events.jsonl#L{line}" for _, lines in reasons for line in lines]
        review = {"arm": arm, "instance_id": task_id,
                  "automatic_signals": " | ".join(dict.fromkeys(label for label, _ in reasons)),
                  "evidence": " | ".join(dict.fromkeys(refs)) or (
                      "grading/grade.json" if grade else "agent.log"),
                  "manual_root_cause": "", "reviewer_rationale": ""}
    return row, review


def summarize(rows):
    graded = [r for r in rows if isinstance(r["resolved"], bool)]
    wins = [r for r in graded if r["resolved"]]
    summary = {"planned": len(rows), "started": sum(r["started"] for r in rows),
               "graded": len(graded), "resolved": len(wins),
               "pass_at_1": len(wins) / len(rows) if len(graded) == len(rows) else None,
               "mean_steps_resolved": mean([r["steps"] for r in wins if r["steps"] is not None])}
    for name in ("steps", "prompt_tokens", "completion_tokens", "wall_seconds"):
        values = [r[name] for r in rows if r[name] is not None]
        summary[name + "_observed_n"] = len(values)
        if "tokens" in name:
            summary["total_" + name] = sum(values) if len(values) == len(rows) else None
        else:
            summary["mean_" + name] = mean(values)
    return summary


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--results", type=Path, default=ROOT / "results")
    p.add_argument("--out", type=Path, required=True, help="Fresh analysis directory.")
    p.add_argument("--reviews", type=Path, help="Completed copy of a prior failure_taxonomy.csv.")
    args = p.parse_args()
    tasks = [(track, task["instance_id"]) for track, name in (
        ("benchmark", "assigned_instances"), ("live", "live_repo_manifest"))
        for task in load(ROOT / "manifests" / (name + ".json"))["instances"]]
    rows, failures = [], []
    reviewed = {}
    if args.reviews:
        with args.reviews.open(encoding="utf-8-sig", newline="") as file:
            reviewed = {(r["arm"], r["instance_id"]): r for r in csv.DictReader(file)}
    for arm in ARMS:
        for track, key in tasks:
            row, review = measure(args.results / arm / key, arm, track, key)
            rows.append(row)
            if review:
                previous = reviewed.get((arm, key), {})
                for field in ("manual_root_cause", "reviewer_rationale"):
                    review[field] = previous.get(field, "")
                failures.append(review)
    summary = {arm: {group: summarize([r for r in rows if r["arm"] == arm and
               (group == "all" or r["track"] == group)]) for group in ("all", "benchmark", "live")}
               for arm in ARMS}
    summary["paired"] = {}
    for left, right in ((ARMS[0], ARMS[1]), (ARMS[0], ARMS[2])):
        pairs = [(a["resolved"], b["resolved"]) for a, b in zip(
            [r for r in rows if r["arm"] == left], [r for r in rows if r["arm"] == right])]
        scored = [(a, b) for a, b in pairs if a is not None and b is not None]
        summary["paired"][f"{right}_minus_{left}"] = {
            "planned_pairs": len(pairs), "graded_pairs": len(scored),
            "gained": sum(not a and b for a,b in scored), "lost": sum(a and not b for a,b in scored),
            "delta_percentage_points": 100 * sum(int(b)-int(a) for a,b in scored) / len(pairs)
            if len(scored) == len(pairs) else None}
    args.out.mkdir(parents=True, exist_ok=False)
    csvfile(args.out / "runs.csv", rows[0].keys(), rows)
    csvfile(args.out / "failure_taxonomy.csv", ["arm", "instance_id", "automatic_signals", "evidence",
            "manual_root_cause", "reviewer_rationale"], failures)
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")


if __name__ == "__main__":
    main()
