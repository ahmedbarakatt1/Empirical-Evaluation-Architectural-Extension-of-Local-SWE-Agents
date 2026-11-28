"""Internal commands executed inside the pinned grader or historical target worker."""

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace


def oracle(mode):
    from swebench.harness.constants import END_TEST_OUTPUT, MAP_REPO_VERSION_TO_SPECS, START_TEST_OUTPUT
    from swebench.harness.grading import get_eval_report, get_logs_eval
    from swebench.harness.test_spec.python import get_test_directives
    from swebench.harness.utils import get_modified_files

    row = json.loads(Path("/oracle.json").read_text())
    evidence = Path("/evidence")
    if mode == "plan":
        plan = {
            "base_commit": row["base_commit"],
            "command": MAP_REPO_VERSION_TO_SPECS[row["repo"]][row["version"]]["test_cmd"],
            "directives": get_test_directives(row),
            "reset_paths": list(get_modified_files(row["test_patch"])),
            "start_marker": START_TEST_OUTPUT, "end_marker": END_TEST_OUTPUT,
        }
        (evidence / "plan.json").write_text(json.dumps(plan, indent=2) + "\n")
        return
    spec = SimpleNamespace(repo=row["repo"], version=row["version"], instance_id=row["instance_id"],
                           FAIL_TO_PASS=json.loads(row["FAIL_TO_PASS"]), PASS_TO_PASS=json.loads(row["PASS_TO_PASS"]))
    reports = {}
    for phase in sys.argv[2:]:
        path = evidence / (phase + ".log")
        statuses, found = get_logs_eval(spec, path)
        # SWE-bench's parser needs a non-null patch indicator. The applied patch,
        # digest and SHA are preserved by the host and recorded for each phase.
        report = get_eval_report(spec, {"instance_id": row["instance_id"], "model_patch": "evaluated"},
                                 path, include_tests_status=True)[row["instance_id"]]
        reports[phase] = {"report": report, "test_output_found": found,
                          "fail_to_pass": {k: statuses.get(k) for k in spec.FAIL_TO_PASS},
                          "pass_to_pass": {k: statuses.get(k) for k in spec.PASS_TO_PASS}}
    (evidence / "oracle-results.json").write_text(json.dumps(reports, indent=2) + "\n")


def run_tests():
    plan = json.loads(Path("/input/plan.json").read_text())
    workspace = Path("/tmp/repo")
    subprocess.run(["git", "init", "--quiet", str(workspace)], check=True)
    os.chdir(workspace)
    subprocess.run(["git", "config", "--global", "--add", "safe.directory", "/base.git"], check=True)
    subprocess.run(["git", "fetch", "--quiet", "--no-tags", "--depth=1", "file:///base.git", plan["base_commit"]], check=True)
    subprocess.run(["git", "checkout", "--quiet", "--detach", "FETCH_HEAD"], check=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    if head != plan["base_commit"]:
        raise ValueError("Wrong repository revision")
    print("Checked out", head, flush=True)
    patch = Path("/input/change.patch")
    if patch.stat().st_size and subprocess.run(["git", "apply", "--binary", str(patch)]).returncode:
        print("SW403: candidate or reference patch did not apply", flush=True)
        return 42
    for name in plan["reset_paths"]:
        if subprocess.run(["git", "cat-file", "-e", "HEAD:" + name], stderr=subprocess.DEVNULL).returncode == 0:
            subprocess.run(["git", "checkout", "HEAD", "--", name], check=True)
        elif Path(name).is_file():
            Path(name).unlink()
    subprocess.run(["git", "apply", "--binary", "/input/tests.patch"], check=True)
    env = {**os.environ, "PYTHONPATH": str(workspace), "PYTHONDONTWRITEBYTECODE": "1"}
    command = plan["command"] + " " + " ".join(shlex.quote(s) for s in plan["directives"])
    print("Command", command, flush=True)
    print(plan["start_marker"], flush=True)
    code = subprocess.run(["bash", "-c", command], env=env).returncode
    print(plan["end_marker"], flush=True)
    print("Test command exit code", code, flush=True)
    return 0


if __name__ == "__main__":
    if sys.argv[1] == "test":
        sys.exit(run_tests())
    oracle(sys.argv[1])
