"""Independently run Click's default suite on base, maintainer and candidate trees."""

import argparse
import hashlib
import json
import os
import subprocess as sp
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path


def git(repo, *args, data=None, env=None, stdout=sp.PIPE):
    return sp.run(["git", "-C", str(repo), *args], input=data, stdout=stdout,
                  stderr=sp.PIPE, env=env, check=True).stdout


def save(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def prepare(repo, row, mode, work, candidate):
    base, merge = row["base_commit"], row["merge_commit"]
    if git(repo, "rev-parse", merge + "^1").decode().strip() != base:
        raise ValueError("Base does not match the merge commit's first parent.")
    hidden = git(repo, "diff", "--binary", base, merge, "--", "tests/")
    if not hidden:
        raise ValueError("The PR has no test patch.")
    env = {**os.environ, "GIT_INDEX_FILE": str((work / "index").resolve())}
    git(repo, "read-tree", base, env=env)
    git(repo, "apply", "--cached", "--binary", "-", data=hidden, env=env)
    if mode == "gold":
        production = git(repo, "diff", "--binary", base, merge, "--", "src/click/")
        git(repo, "apply", "--cached", "--binary", "-", data=production, env=env)
    elif mode == "candidate" and candidate.strip():
        # Only production package edits count. New reproduction scripts and edits
        # to tests/configuration never enter the independent grading tree.
        git(repo, "apply", "--cached", "--binary", "--include=src/click/**",
            "-", data=candidate, env=env)
    tree = git(repo, "write-tree", env=env).decode().strip()
    with (work / "source.tar").open("wb") as file:
        git(repo, "archive", "--format=tar", tree, stdout=file)
    return hashlib.sha256(hidden).hexdigest()


def junit(path):
    tests = {}
    for tc in ET.parse(path).iter("testcase"):
        name = tc.get("classname", "") + "::" + tc.get("name", "")
        tests[name] = next((key for key in ("failure", "error", "skipped")
                            if tc.find(key) is not None), "pass")
    return tests


def suite(image, work, out):
    command = ("set -eu\nmkdir /tmp/repo\ntar xf /tmp/source.tar -C /tmp/repo\n"
               "cd /tmp/repo\npython -m pip install --no-index --no-build-isolation --no-deps .\n"
               "export PYTHONPATH=/tmp/repo/src\n"
               "python -m pytest -q --tb=short --junitxml=/tmp/results.xml")
    container = sp.check_output(
        ["docker", "create", "--network=none", "--cap-drop=ALL",
         "--security-opt=no-new-privileges", "--pids-limit=256", "--memory=1g",
         "--cpus=2", image, "sh", "-c", command], text=True).strip()
    try:
        sp.run(["docker", "cp", str(work / "source.tar"), container + ":/tmp/source.tar"], check=True)
        with (out / "pytest.log").open("wb") as log:
            sp.run(["docker", "start", "-a", container], stdout=log, stderr=sp.STDOUT,
                   timeout=600, check=False)
        exit_code = int(sp.check_output(["docker", "inspect", "-f", "{{.State.ExitCode}}", container]))
        sp.run(["docker", "cp", container + ":/tmp/results.xml", str(out / "junit.xml")], check=True)
    finally:
        sp.run(["docker", "rm", "-f", container], stdout=sp.DEVNULL, check=False)
    return exit_code, junit(out / "junit.xml")


def evaluate(args, row):
    candidate = args.patch.read_bytes() if args.patch else b""
    outcomes = {}
    report = {"instance_id": row["instance_id"], "status": "error", "resolved": None,
              "image": args.image, "base_commit": row["base_commit"], "merge_commit": row["merge_commit"],
              "candidate_sha256": hashlib.sha256(candidate).hexdigest() if args.patch else None}
    try:
        report["image_id"] = sp.check_output(
            ["docker", "image", "inspect", "-f", "{{.Id}}", args.image], text=True).strip()
        modes = ["base", "gold"]
        if args.controls:
            calibration = json.loads((args.controls / "grade.json").read_text())
            if (calibration.get("status") != "controls_validated" or
                    any(report[k] != calibration.get(k) for k in
                        ("instance_id", "base_commit", "merge_commit", "image_id"))):
                raise ValueError("Calibration and candidate inputs differ.")
            outcomes = {mode: junit(args.controls / mode / "junit.xml") for mode in modes}
            for mode in modes:
                actual = hashlib.sha256((args.controls / mode / "junit.xml").read_bytes()).hexdigest()
                if actual != calibration["control_junit_sha256"][mode]:
                    raise ValueError(f"Calibration XML changed for {mode}.")
            report.update(control_status="validated", fail_to_pass=calibration["fail_to_pass"],
                          controls_path=os.path.relpath(args.controls, args.out).replace(os.sep, "/"))
            modes = []
        if args.patch:
            modes.append("candidate")
        for mode in modes:
            out = args.out / mode
            out.mkdir()
            with tempfile.TemporaryDirectory(dir=args.out) as tmp:
                try:
                    digest = prepare(args.repo_cache, row, mode, Path(tmp), candidate)
                except sp.CalledProcessError as e:
                    (out / "prepare.log").write_bytes(e.stderr or b"")
                    if mode == "candidate" and e.cmd[3:4] == ["apply"]:
                        report.update(status="patch_apply_failed", resolved=False)
                        break
                    raise
                report["hidden_test_patch_sha256"] = digest
                if args.controls and digest != calibration["hidden_test_patch_sha256"]:
                    raise ValueError("Hidden test patch differs from the calibrated patch.")
                code, tests = suite(report["image_id"], Path(tmp), out)
            outcomes[mode] = tests
            if not tests or code not in (0, 1):
                raise ValueError(f"{mode}: suite infrastructure error (pytest {code}).")
            if mode == "gold":
                red = sorted(k for k, val in outcomes["base"].items() if val == "failure")
                if not red or code or any(tests.get(k) != "pass" for k in red):
                    raise ValueError("Hidden tests did not demonstrate red-to-green on the controls.")
                report.update(control_status="validated", fail_to_pass=red, status="controls_validated")
                report["control_junit_sha256"] = {
                    m: hashlib.sha256((args.out / m / "junit.xml").read_bytes()).hexdigest()
                    for m in ("base", "gold")}
            if mode == "candidate":
                required = {k for k, val in outcomes["gold"].items() if val == "pass"}
                report["resolved"] = code == 0 and all(tests.get(k) == "pass" for k in required)
                report["status"] = "resolved" if report["resolved"] else "unresolved"
    except (OSError, ValueError, KeyError, ET.ParseError, sp.SubprocessError) as e:
        report.update(status="error", error=str(e), resolved=None)
    report["counts"] = {mode: {v: list(tests.values()).count(v) for v in sorted(set(tests.values()))}
                        for mode, tests in outcomes.items()}
    save(args.out / "grade.json", report)
    print(row["instance_id"], report["status"])
    return 2 if report["status"] == "error" else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--instance", required=True)
    parser.add_argument("--repo-cache", type=Path, required=True)
    parser.add_argument("--patch", type=Path, help="Omit to run red/green grader calibration only.")
    parser.add_argument("--controls", type=Path, help="Use matching previously validated controls.")
    parser.add_argument("--image", default="sw403-click-tests:1")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.controls and not args.patch:
        parser.error("--controls requires a candidate patch.")
    rows = json.loads(args.manifest.read_text(encoding="utf-8"))["instances"]
    row = next(item for item in rows if item["instance_id"] == args.instance)
    args.out.mkdir(parents=True, exist_ok=False)
    return evaluate(args, row)


if __name__ == "__main__":
    raise SystemExit(main())
