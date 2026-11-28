"""Run a fixed paired experimental arm across the two manifests, one task at a time."""

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
H = ROOT / "harness"
ARMS = {"baseline-16k": (16384, "http://litellm:4000/v1"),
        "baseline-32k": (32768, "http://litellm:4000/v1"),
        "intervention-16k": (16384, "http://intervention:8080/v1")}
BLIND = ("instance_id", "repo", "base_commit", "problem_statement")


def inspect_attempt(folder):
    """Read and qualify immutable raw artifacts for both grading and reporting."""
    run, metrics, events = {}, {}, []
    def result(status, reference=None):
        return run, metrics, events, status, reference

    if not folder.is_dir():
        return result("missing")
    for name in ("run.json", "metrics.json", "events.jsonl"):
        path = folder / name
        if not path.is_file():
            if name == "metrics.json":
                continue  # Interrupted attempts can still have recorded model responses.
            fallback = next((p for p in ("run.json", "agent.log") if (folder / p).is_file()), None)
            return result("incomplete_evidence", fallback)
        line_no = None
        try:
            with path.open(encoding="utf-8-sig") as stream:
                if name == "events.jsonl":
                    for line_no, line in enumerate(stream, 1):
                        if line.strip():
                            value = json.loads(line)
                            if not isinstance(value, dict) or not value.get("kind"):
                                raise ValueError("SDK event lacks a kind")
                            events.append((line_no, value))
                else:
                    value = json.load(stream)
                    if not isinstance(value, dict):
                        raise ValueError("Expected a JSON object")
                    if name == "run.json":
                        run = value
                    else:
                        metrics = value
        except (ValueError, OSError) as exc:
            print(f"{path}: {exc}", file=sys.stderr)
            return result("invalid_evidence", name + (f"#L{line_no}" if line_no else ""))
    has_response = any(
        (e.get("source") == "agent" and e["kind"] in ("MessageEvent", "ActionEvent"))
        for _, e in events
    )
    has_usage = any(isinstance(metrics.get(key), (int, float)) and metrics[key] > 0
                    for key in ("prompt_tokens", "completion_tokens"))
    if not events and has_usage:
        return result("incomplete_evidence", "events.jsonl")
    if not (has_response or has_usage):
        return result("no_inference", "events.jsonl")
    if not run or not (folder / "candidate.patch").is_file():
        return result("incomplete_evidence", "run.json")
    return result("ready")


def read_grade(folder, key):
    path = folder / "grading" / "grade.json"
    if not path.is_file():
        return {"status": "ungraded", "resolved": None}
    try:
        grade = json.loads(path.read_text(encoding="utf-8-sig"))
        if (not isinstance(grade, dict) or grade.get("instance_id") != key or
                "resolved" not in grade or type(grade["resolved"]) not in (bool, type(None))):
            raise ValueError("Grade does not identify this task or a valid verdict")
        expected = grade.get("patch_sha256") or grade.get("candidate_sha256")
        if isinstance(grade["resolved"], bool):
            actual = hashlib.sha256((folder / "candidate.patch").read_bytes()).hexdigest()
            if actual != expected:
                raise ValueError("Grade does not match the candidate patch")
        return grade
    except (ValueError, OSError) as exc:
        print(f"{path}: {exc}", file=sys.stderr)
        return {"status": "invalid_grade", "resolved": None}


def invoke(name, *args):
    return subprocess.run([sys.executable, str(H / name), *map(str, args)]).returncode


def save_proxy_log(directory):
    run = directory / "run.json"
    target = directory / "proxy.log"
    if not run.is_file() or target.exists():
        return
    meta = json.loads(run.read_text(encoding="utf-8"))
    command = ["docker", "compose", "-f", str(H / "docker-compose.yml"),
               "-f", str(ROOT / "intervention" / "docker-compose.yml"), "ps", "-q", "intervention"]
    container = subprocess.check_output(command, text=True).strip()
    if not container:
        raise RuntimeError("Intervention log unavailable; keep service running while collecting evidence.")
    # The jobs are sequential. Allow small host/VM timestamp offsets at the edges.
    start = datetime.fromisoformat(meta["started_utc"]) - timedelta(seconds=2)
    end = datetime.fromisoformat(meta["ended_utc"]) + timedelta(seconds=2)
    result = subprocess.run(["docker", "logs", "--since", start.isoformat(), "--until",
                             end.isoformat(), container], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            check=True)
    target.write_bytes(result.stdout)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arm", choices=ARMS, required=True)
    parser.add_argument("--cache-root", type=Path, required=True,
                        help="Source repositories stored by short name, e.g. click, django.")
    parser.add_argument("--benchmark-cache", type=Path, help="Optional separate root of per-instance shallow repos.")
    parser.add_argument("--image-cache", type=Path, help="Optional drive-backed archive cache for benchmark grading.")
    parser.add_argument("--out", type=Path, default=ROOT / "results")
    parser.add_argument("--only", action="append", default=[], help="Limit to IDs, for recovery or staging.")
    parser.add_argument("--image-map", type=Path, help="JSON mapping repository or instance ID to worker image.")
    parser.add_argument("--iterations", type=int, default=12)
    parser.add_argument("--timeout", type=int, default=1200)
    args = parser.parse_args()
    images = json.loads(args.image_map.read_text()) if args.image_map else {}
    planned = []
    for track, filename in (("benchmark", "assigned_instances.json"), ("live", "live_repo_manifest.json")):
        manifest = ROOT / "manifests" / filename
        tasks = json.loads(manifest.read_text(encoding="utf-8"))["instances"]
        if len(tasks) != 4:
            parser.error(f"{track} requires four distinct tasks.")
        for task in tasks:
            planned.append((track, manifest, task))
    if len(planned) != 8 or len({t["instance_id"] for _, _, t in planned}) != 8:
        parser.error("The two manifests must define eight distinct tasks.")
    if set(args.only) - {t["instance_id"] for _, _, t in planned}:
        parser.error("Unknown --only ID.")
    # Preserve the sampled order; reverse the second arm to counterbalance ordering.
    if args.arm == "baseline-32k":
        planned.reverse()
    ctx, url = ARMS[args.arm]
    failed = False
    for track, manifest, task in planned:
        key = task["instance_id"]
        if args.only and key not in args.only:
            continue
        directory = args.out / args.arm / key
        cache_root = (args.benchmark_cache or args.cache_root) if track == "benchmark" else args.cache_root
        cache = cache_root / key
        if not cache.is_dir():
            cache = cache_root / task["repo"].split("/")[1]
        if track == "live" and not cache.is_dir():
            parser.error(f"Full Click checkout required under {cache}.")
        # Keep raw attempts immutable. A stopped batch can resume grading from saved evidence.
        if not directory.exists():
            with tempfile.TemporaryDirectory() as tmp:
                public = Path(tmp) / "task.json"
                public.write_text(json.dumps({k: task[k] for k in BLIND}), encoding="utf-8")
                cmd = ["--task", public, "--out", directory, "--context", ctx, "--base-url", url,
                       "--max-iterations", args.iterations, "--timeout", args.timeout, "--prompt-profile", "compact"]
                if cache.is_dir():
                    cmd.extend(["--repo-cache", cache])
                image = images.get(key, images.get(task["repo"]))
                if image:
                    cmd.extend(["--image", image])
                invoke("run_agent.py", *cmd)
        patch = directory / "candidate.patch"
        grade = directory / "grading"
        if args.arm == "intervention-16k":
            save_proxy_log(directory)
        run, _, _, evidence_status, _ = inspect_attempt(directory)
        if evidence_status != "ready":
            print(f"{key}: {evidence_status} at {directory}", file=sys.stderr)
            failed = True
            continue
        if (run["context"], run["base_url"], run["max_iterations"], run["timeout_seconds"],
            run.get("system_prompt_profile"), run.get("max_output_tokens"), run["task"]) != (
                ctx, url, args.iterations, args.timeout, "compact", 160, {k: task[k] for k in BLIND}):
            raise ValueError(f"Existing attempt has incompatible configuration: {directory}")
        if not grade.exists():
            cmd = ["--manifest", manifest, "--instance", key, "--patch", patch, "--out", grade]
            if track == "live":
                calibration = args.out / "controls" / key
                if (calibration / "grade.json").is_file():
                    cmd.extend(["--controls", calibration])
                status = invoke("grade_click.py", *cmd, "--repo-cache", cache)
            else:
                if cache.is_dir():
                    cmd.extend(["--repo-cache", cache])
                calibration = args.out / "controls" / "benchmark" / key
                if (calibration / "grade.json").is_file():
                    cmd.extend(["--controls", calibration])
                if args.image_cache:
                    cmd.extend(["--image-cache", args.image_cache])
                status = invoke("grade_benchmark.py", *cmd)
            failed |= bool(status)
        failed |= read_grade(directory, key)["resolved"] is None
    return 2 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
