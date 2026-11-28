"""Grade against SWE-bench's test directives and oracle using the local historical runtime."""

import hashlib
import json
import shutil
import subprocess
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

HELPER = Path(__file__).with_name("benchmark_oracle.py").resolve()
BACKEND = "source-snapshot-swebench-3.0.17"


def fingerprint(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def bind(source, target, readonly=True):
    return ["--mount", f"type=bind,src={source.resolve()},dst={target}" + (",readonly" if readonly else "")]


def execute(image, mounts, mode, output, timeout):
    name = "sw403-score-" + uuid.uuid4().hex
    command = ["docker", "run", "--rm", "--name", name, "--pull", "never", "--network", "none",
               "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "192",
               "--memory", "768m", "--cpus", "1", *bind(HELPER, "/grade.py"), *mounts,
               "--entrypoint", "python", image, "/grade.py", *mode]
    try:
        with output.open("wb") as stream:
            return subprocess.run(command, stdout=stream, stderr=subprocess.STDOUT, timeout=timeout).returncode
    except subprocess.TimeoutExpired:
        subprocess.run(["docker", "rm", "-f", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        raise


def source_grade(row, patch, directory, timeout, repo, target, grader, controls=None, controls_only=False):
    started = datetime.now(timezone.utc).isoformat()
    if not repo or not repo.is_dir():
        raise ValueError("Source-snapshot grading requires --repo-cache pointing to the buggy Git revision.")
    target = subprocess.check_output(["docker", "image", "inspect", target, "--format", "{{.Id}}"], text=True).strip()
    helper_sha = fingerprint(HELPER)
    identity = {"backend": BACKEND, "base_commit": row["base_commit"], "instance_id": row["instance_id"],
                "target_image_id": target, "controller_image_id": grader, "helper_sha256": helper_sha,
                "hidden_test_sha256": hashlib.sha256(row["test_patch"].encode()).hexdigest()}
    phases = ["base", "gold"]
    if controls:
        previous = json.loads((controls / "grade.json").read_text(encoding="utf-8"))
        if (not previous.get("controls_validated") or
                any(previous.get(k) != v for k, v in identity.items()) or
                any(fingerprint(controls / name) != saved for name, saved in previous["control_files"].items())):
            raise ValueError("Stored control evidence does not match the frozen case and runtime.")
        phases.clear()
    invalid_candidate = False
    if not controls_only:
        phases.append("candidate")
    with tempfile.TemporaryDirectory(dir=directory) as temporary:
        private = Path(temporary)
        oracle = private / "oracle.json"
        oracle.write_text(json.dumps(row), encoding="utf-8")
        oracle_mounts = [*bind(oracle, "/oracle.json"), *bind(directory, "/evidence", False)]
        if execute(grader, oracle_mounts, ["plan"], directory / "plan.log", timeout):
            raise ValueError("Official test planning failed; inspect plan.log.")
        for phase in phases:
            inputs = private / phase
            inputs.mkdir()
            shutil.copyfile(directory / "plan.json", inputs / "plan.json")
            (inputs / "tests.patch").write_bytes(row["test_patch"].encode("utf-8"))
            change = {"base": "", "gold": row["patch"], "candidate": patch}[phase]
            (inputs / "change.patch").write_bytes(change.encode("utf-8"))
            code = execute(target, [*bind(repo, "/base.git"), *bind(inputs, "/input")], ["test"],
                           directory / (phase + ".log"), timeout)
            if code == 42 and phase == "candidate":
                invalid_candidate = True
                break
            if code:
                raise ValueError(f"Test environment failed during {phase}; inspect {phase}.log.")
        scored = [phase for phase in phases if not (phase == "candidate" and invalid_candidate)]
        if execute(grader, oracle_mounts, ["score", *scored], directory / "score.log", timeout):
            raise ValueError("Official log parser failed; inspect score.log.")
    data = json.loads((directory / "oracle-results.json").read_text(encoding="utf-8"))
    if not controls:
        base, gold = data["base"], data["gold"]
        red = base["fail_to_pass"]
        if not (base["test_output_found"] and red and all(v in {"FAILED", "ERROR"} for v in red.values())
                and not base["report"]["resolved"] and gold["report"]["resolved"]):
            raise ValueError("Reference calibration failed; inspect oracle-results.json and raw test logs.")
    result = {**identity, "controls_validated": True, "evidence": "oracle-results.json",
              "started_utc": started, "ended_utc": datetime.now(timezone.utc).isoformat(),
              "cpu_limit": 1, "memory_limit_mib": 768}
    if controls:
        result["controls_directory"] = str(controls.resolve())
    else:
        result["control_files"] = {n: fingerprint(directory / n) for n in ("base.log", "gold.log", "plan.json", "oracle-results.json")}
    if controls_only:
        return {**result, "status": "controls_validated", "resolved": None}
    if invalid_candidate:
        return {**result, "status": "invalid_patch", "resolved": False, "evidence": "candidate.log"}
    if not data["candidate"]["test_output_found"]:
        raise ValueError("Candidate output has no valid test boundaries.")
    resolved = data["candidate"]["report"]["resolved"]
    return {**result, "status": "resolved" if resolved else "unresolved", "resolved": resolved}
