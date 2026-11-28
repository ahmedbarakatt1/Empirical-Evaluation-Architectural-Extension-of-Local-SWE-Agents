"""Run a fixed paired experimental arm across the two manifests, one task at a time."""

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
H = ROOT / "harness"
ARMS = {"baseline-16k": (16384, "http://litellm:4000/v1"),
        "baseline-32k": (32768, "http://litellm:4000/v1"),
        "intervention-16k": (16384, "http://intervention:8080/v1")}
BLIND = ("instance_id", "repo", "base_commit", "problem_statement")


def invoke(name, *args):
    return subprocess.run([sys.executable, str(H / name), *map(str, args)]).returncode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arm", choices=ARMS, required=True)
    parser.add_argument("--cache-root", type=Path, required=True,
                        help="Source repositories stored by short name, e.g. click, django.")
    parser.add_argument("--benchmark-cache", type=Path, help="Optional separate root of per-instance shallow repos.")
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
        for task in json.loads(manifest.read_text(encoding="utf-8"))["instances"]:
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
                       "--max-iterations", args.iterations, "--timeout", args.timeout]
                if cache.is_dir():
                    cmd.extend(["--repo-cache", cache])
                image = images.get(key, images.get(task["repo"]))
                if image:
                    cmd.extend(["--image", image])
                invoke("run_agent.py", *cmd)
        meta = directory / "run.json"
        patch = directory / "candidate.patch"
        grade = directory / "grading"
        if not meta.is_file() or not patch.is_file() or not (directory / "events.jsonl").is_file():
            print(f"{key}: incomplete agent evidence at {directory}", file=sys.stderr)
            failed = True
            continue
        run = json.loads(meta.read_text())
        metrics_file = directory / "metrics.json"
        metrics = json.loads(metrics_file.read_text()) if metrics_file.exists() else {}
        events = (json.loads(line) for line in
                  (directory / "events.jsonl").read_text(encoding="utf-8").splitlines() if line.strip())
        inference_observed = bool(metrics.get("prompt_tokens")) or any(
            e.get("kind") == "ActionEvent" or
            (e.get("source") == "agent" and e.get("kind") == "MessageEvent") for e in events)
        if not inference_observed:
            print(f"{key}: no recorded model response; inspect agent.log before grading", file=sys.stderr)
            failed = True
            continue
        if (run["context"], run["base_url"], run["max_iterations"], run["timeout_seconds"],
            run["task"]["base_commit"]) != (ctx, url, args.iterations, args.timeout, task["base_commit"]):
            raise ValueError(f"Existing attempt has incompatible configuration: {directory}")
        if not grade.exists():
            cmd = ["--manifest", manifest, "--instance", key, "--patch", patch, "--out", grade]
            if track == "live":
                calibration = args.out / "controls" / key
                if (calibration / "grade.json").is_file():
                    cmd.extend(["--controls", calibration])
                status = invoke("grade_click.py", *cmd, "--repo-cache", cache)
            else:
                status = invoke("grade_benchmark.py", *cmd)
            failed |= bool(status)
        else:
            verdict = grade / "grade.json"
            failed |= not verdict.is_file() or json.loads(verdict.read_text())["resolved"] is None
    return 2 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
