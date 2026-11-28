"""Tabulate one immutable attempt per task and arm. Only graded, complete arms get a Pass@1."""

import argparse
import csv
import json
import os
import re
import statistics
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "harness"))
from run_eval import ARMS, inspect_attempt, read_grade


def load(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def mean(values):
    return round(statistics.mean(values), 3) if values else None


def csvfile(path, columns, rows):
    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, columns)
        writer.writeheader()
        writer.writerows(rows)


def proxy_counts(folder):
    log = folder / "proxy.log"
    if not log.is_file():
        return {"proxy_decisions": None, "proxy_repairs": None}
    decisions = []
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("{"):
            record = json.loads(line)
            if "decision" in record:
                decisions.append(record["decision"])
    return {"proxy_decisions": len(decisions),
            "proxy_repairs": sum(value.startswith("repaired_") for value in decisions)}


def signals(events):
    """These are review leads; faults printed by tests can also be the intended bug."""
    markers = [
        ("context_limit", r"(maximum context length|context.window exceeded|context_length_exceeded)"),
        ("malformed_tool_call", r"(invalid (?:tool.*arguments|json)|jsondecodeerror|tool call.*parse error)"),
        ("missing_dependency_or_symbol", r"(modulenotfounderror|cannot import name|attributeerror:)"),
        ("sandbox_error", r"(out of memory|permission denied|no space left on device)"),
        ("inference_timeout", r"(LLMTimeoutError|APITimeoutError|litellm\.Timeout)"),
    ]
    consecutive = []
    for index, event in events:
        kind = event.get("kind")
        if kind == "ActionEvent":
            action = event.get("action")
            if action is None:
                yield "non_executable_tool_call", [index]
                action = (event.get("tool_call") or {}).get("function")
            signature = (event.get("tool_name"), json.dumps(action, sort_keys=True))
            consecutive.append((signature, index))
            if len(consecutive) >= 3 and len({r[0] for r in consecutive[-3:]}) == 1:
                yield "repeated_action", [r[1] for r in consecutive[-3:]]
        if kind == "MessageEvent" and event.get("source") == "agent":
            message = event.get("llm_message") or {}
            for part in message.get("content") or []:
                if not isinstance(part, dict):
                    continue
                content = part.get("text", "").strip()
                fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", content, re.DOTALL | re.IGNORECASE)
                try:
                    obj = json.loads(fenced.group(1) if fenced else content)
                except ValueError:
                    continue
                if isinstance(obj, dict) and isinstance(obj.get("name"), str) and "arguments" in obj:
                    yield "tool_call_returned_as_text", [index]
                    break
        if kind in {"ObservationEvent", "AgentErrorEvent", "ConversationErrorEvent", "UserRejectObservation"}:
            content = json.dumps(event.get("observation", event.get("error", event)), ensure_ascii=False)
            for label, pattern in markers:
                if re.search(pattern, content, re.IGNORECASE):
                    yield label, [index]


def measure(folder, arm, track, task_id, out=ROOT, task=None):
    run, metrics, events, status, problem_ref = inspect_attempt(folder)
    if status == "ready" and arm in ARMS:
        context, url = ARMS[arm]
        public = run.get("task") or {}
        matches_task = public.get("instance_id") == task_id
        if task:
            matches_task = matches_task and all(public.get(k) == task[k] for k in
                                                ("repo", "base_commit", "problem_statement"))
        if (not matches_task or run.get("system_prompt_profile") != "compact" or run.get("max_output_tokens") != 160 or
                (run.get("context"), run.get("base_url")) != (context, url)):
            status, problem_ref = "incompatible_run", "run.json"
    eligible = status == "ready"
    grade = read_grade(folder, task_id) if eligible else {}
    actions = sum(e.get("kind") == "ActionEvent" for _, e in events)
    resolved = grade.get("resolved")
    row = {"arm": arm, "track": track, "instance_id": task_id,
           "started": bool(run) or (folder / "agent.log").is_file(),
           "grade_status": grade.get("status", status),
           "resolved": resolved, "steps": actions if eligible else None,
           "prompt_tokens": metrics.get("prompt_tokens") if eligible else None,
           "completion_tokens": metrics.get("completion_tokens") if eligible else None,
           "wall_seconds": metrics.get("wall_seconds") if eligible else None}
    row.update(proxy_counts(folder))
    reasons = list(signals(events))
    if run.get("timed_out"):
        reasons.append(("wall_time_limit", []))
    if metrics.get("execution_status") == "stuck":
        reasons.append(("sdk_stuck", []))
    if (folder / "candidate.patch").is_file() and not (folder / "candidate.patch").stat().st_size and eligible:
        reasons.append(("no_candidate_patch", []))
    if not eligible and status != "missing":
        reasons.append((status, []))
    if grade.get("status") in {"error", "grader_error", "invalid_grade"}:
        reasons.append((grade["status"], []))
    if resolved is False and not reasons:
        reasons.append(("failed_tests_require_review", []))
    review = None
    if resolved is not True and status != "missing":
        refs = [f"events.jsonl#L{line}" for _, lines in reasons for line in lines]
        for ref in (problem_ref, "run.json" if run.get("timed_out") else None,
                    "metrics.json" if metrics.get("execution_status") == "stuck" else None,
                    "candidate.patch" if any(r[0] == "no_candidate_patch" for r in reasons) else None,
                    "grading/grade.json", "grading/candidate/pytest.log",
                    "agent.log" if not refs else None):
            if ref and (folder / ref.split("#", 1)[0]).is_file():
                refs.append(ref)
        if isinstance(grade.get("evidence"), str):
            grading = (folder / "grading").resolve()
            detail = (grading / grade["evidence"]).resolve()
            if detail.is_relative_to(grading) and detail.is_file():
                refs.append(detail.relative_to(folder.resolve()).as_posix())
        def link(ref):
            file, _, anchor = ref.partition("#")
            target = (folder / file).resolve()
            try:
                value = Path(os.path.relpath(target, out.resolve())).as_posix()
            except ValueError:  # Different Windows drives cannot share a relative link.
                value = target.as_uri()
            return value + ("#" + anchor if anchor else "")
        review = {"arm": arm, "instance_id": task_id,
                  "automatic_signals": " | ".join(dict.fromkeys(label for label, _ in reasons)),
                  "evidence": " | ".join(link(ref) for ref in dict.fromkeys(refs)),
                  "manual_root_cause": "", "reviewer_rationale": ""}
    return row, review


def summarize(rows):
    graded = [r for r in rows if isinstance(r["resolved"], bool)]
    wins = [r for r in graded if r["resolved"]]
    summary = {"planned": len(rows), "started": sum(r["started"] for r in rows),
               "graded": len(graded), "resolved": len(wins),
               "pass_at_1": len(wins) / len(rows) if rows and len(graded) == len(rows) else None,
               "mean_steps_resolved": mean([r["steps"] for r in wins if r["steps"] is not None])}
    for name in ("steps", "prompt_tokens", "completion_tokens", "wall_seconds"):
        values = [r[name] for r in rows if r[name] is not None]
        summary[name + "_observed_n"] = len(values)
        if "tokens" in name:
            summary["total_" + name] = sum(values) if rows and len(values) == len(rows) else None
        else:
            summary["mean_" + name] = mean(values)
    return summary


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--results", type=Path, default=ROOT / "results")
    p.add_argument("--out", type=Path, required=True, help="Directory with no existing generated output files.")
    p.add_argument("--reviews", type=Path, action="append", default=[], help="Qualitative review CSV; repeat for multiple arms.")
    args = p.parse_args()
    tasks = [(track, task) for track, name in (
        ("benchmark", "assigned_instances"), ("live", "live_repo_manifest"))
        for task in load(ROOT / "manifests" / (name + ".json"))["instances"]]
    if (len({task["instance_id"] for _, task in tasks}) != 8 or
            any(sum(t == track for t, _ in tasks) != 4 for track in ("benchmark", "live"))):
        p.error("Each track must contain four distinct IDs, unique across the two manifests.")
    rows, failures = [], []
    reviewed = {}
    for source in args.reviews:
        with source.open(encoding="utf-8-sig", newline="") as file:
            for record in csv.DictReader(file):
                review_key = record["arm"], record["instance_id"]
                if review_key in reviewed:
                    p.error(f"Two reviews supplied for {review_key}.")
                reviewed[review_key] = record
    for arm in ARMS:
        for track, task in tasks:
            key = task["instance_id"]
            row, review = measure(args.results / arm / key, arm, track, key, args.out, task)
            rows.append(row)
            if review:
                previous = reviewed.get((arm, key), {})
                for field in ("manual_root_cause", "reviewer_rationale", "evidence_lines", "certainty", "reviewer"):
                    review[field] = previous.get(field, "")
                failures.append(review)
    summary = {arm: {group: summarize([r for r in rows if r["arm"] == arm and
               (group == "all" or r["track"] == group)]) for group in ("all", "benchmark", "live")}
               for arm in ARMS}
    summary["paired"] = {}
    for left, right in (("baseline-16k", "baseline-32k"), ("baseline-16k", "intervention-16k")):
        pairs = [(a["resolved"], b["resolved"]) for a, b in zip(
            [r for r in rows if r["arm"] == left], [r for r in rows if r["arm"] == right])]
        scored = [(a, b) for a, b in pairs if a is not None and b is not None]
        summary["paired"][f"{right}_minus_{left}"] = {
            "planned_pairs": len(pairs), "graded_pairs": len(scored),
            "gained": sum(not a and b for a,b in scored), "lost": sum(a and not b for a,b in scored),
            "delta_percentage_points": 100 * sum(int(b)-int(a) for a,b in scored) / len(pairs)
            if pairs and len(scored) == len(pairs) else None}
    args.out.mkdir(parents=True, exist_ok=True)
    if any((args.out / name).exists() for name in ("runs.csv", "failure_taxonomy.csv", "summary.json")):
        p.error("Generated analysis files already exist. Choose another output directory.")
    csvfile(args.out / "runs.csv", rows[0].keys(), rows)
    csvfile(args.out / "failure_taxonomy.csv", ["arm", "instance_id", "automatic_signals", "evidence",
            "manual_root_cause", "reviewer_rationale", "evidence_lines", "certainty", "reviewer"], failures)
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")


if __name__ == "__main__":
    main()
