"""Grade one benchmark patch in a fresh official SWE-bench instance.

Run from the Docker host. The controller uses the host Docker socket to start
an official sibling test container. Only the trusted grader gets socket access.
"""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from contextlib import ExitStack
from pathlib import Path

MANIFESTS = Path(__file__).resolve().parents[1] / "manifests"
sys.path.insert(0, str(MANIFESTS))
from sample_benchmark import BLIND_COLUMNS, DATASET, REVISION, SHA256, load_rows
from registry_archive import cached_image
from benchmark_source import source_grade

BASE = "python:3.11.13-slim-bookworm@sha256:cec9aa7aa96eea4fa036e9b82be1e6b325f2e3707f462d885868df51ec0a4b47"
MODEL_KEY = "candidate"
LOCK = MANIFESTS / "grader-requirements.lock"
# Sum of the registry's compressed sizes and the uncompressed gzip layer
# lengths of each locked amd64 manifest, plus headroom for working files.
STAGING_BYTES = {"django__django-13660": 4_700_000_000, "sympy__sympy-24213": 4_550_000_000,
                 "sympy__sympy-22005": 4_510_000_000, "psf__requests-3362": 4_360_000_000}


def insufficient_docker_space(instance):
    docker_vhd = Path(os.environ.get("LOCALAPPDATA", ".")) / "Docker/wsl/disk/docker_data.vhdx"
    if os.name == "nt" and docker_vhd.is_file() and instance in STAGING_BYTES:
        return shutil.disk_usage(docker_vhd.parent).free < STAGING_BYTES[instance]
    return False


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")


def docker(args, log):
    cmd = ["docker", *map(str, args)]
    log.write(json.dumps(cmd) + "\n")
    log.flush()
    subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, check=True)


def collect_verdict(directory, run_id, instance):
    base = Path("logs", "run_evaluation", run_id, MODEL_KEY, instance)
    report_path = directory / base / "report.json"
    if report_path.is_file():
        detail = json.loads(report_path.read_text(encoding="utf-8"))[instance]
        resolved = detail["resolved"]
        return {"status": "resolved" if resolved else "unresolved", "resolved": resolved,
                "evidence": (base / "report.json").as_posix()}
    instance_log = directory / base / "run_instance.log"
    if instance_log.is_file():
        content = instance_log.read_text(encoding="utf-8", errors="replace")
        if ">>>>> Patch Apply Failed" in content:
            return {"status": "invalid_patch", "resolved": False,
                    "evidence": (base / "run_instance.log").as_posix()}
        return {"status": "grader_error", "resolved": None,
                "evidence": (base / "run_instance.log").as_posix()}
    return {"status": "grader_error", "resolved": None, "evidence": "grader.log"}


def build_controller(root, log):
    shutil.copyfile(LOCK, root / "requirements.lock")
    recipe = (
        f"FROM {BASE}\n"
        "ENV GIT_PYTHON_REFRESH=quiet PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1\n"
        "COPY requirements.lock /tmp/requirements.lock\n"
        "RUN pip install --no-cache-dir --only-binary=:all: --require-hashes -r /tmp/requirements.lock\n"
    )
    (root / "Dockerfile").write_text(recipe, encoding="utf-8")
    build_hash = hashlib.sha256(recipe.encode() + LOCK.read_bytes()).hexdigest()
    tag = "sw403/swebench-grader:" + build_hash[:24]
    lookup = ["docker", "image", "inspect", tag, "--format", "{{.Id}}"]
    existing = subprocess.run(lookup, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    if existing.returncode == 0:
        return existing.stdout.strip()
    docker(["build", "--platform", "linux/amd64", "--load", "-t", tag, root], log)
    return subprocess.check_output(lookup, text=True).strip()


def official_grade(row, patch, directory, timeout, log, image_cache=None):
    if insufficient_docker_space(row["instance_id"]):
        raise OSError("Insufficient space on Docker Desktop's data volume for this official image.")
    run_id = "lab-" + uuid.uuid4().hex[:16]
    image_repo = "swebench/sweb.eval.x86_64." + row["instance_id"].lower().replace("__", "_1776_")
    locked = json.loads((MANIFESTS / "benchmark-images.json").read_text(encoding="utf-8"))
    digest = locked["instances"].get(row["instance_id"])
    image_tag = "latest"
    instance_config = None
    with tempfile.TemporaryDirectory(prefix="swebench-grade-") as tmp, ExitStack() as cleanup:
        root = Path(tmp)
        controller = build_controller(root, log)
        if image_cache:
            if not digest:
                raise ValueError("Image-cache mode requires a pinned amd64 manifest digest for this case.")
            image_tag = run_id
            instance_config = cleanup.enter_context(
                cached_image(image_cache, image_repo, digest, f"{image_repo}:{image_tag}", log)
            )
        elif digest:
            reference = f"{image_repo}@{digest}"
            present = subprocess.run(["docker", "image", "inspect", reference],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if present.returncode:
                docker(["pull", "--platform", locked["platform"], reference], log)
            image_tag = "snapshot-" + digest[7:23]
            docker(["tag", reference, f"{image_repo}:{image_tag}"], log)
        # Prepare the withheld oracle only after the image build. Never mount it in the agent.
        oracle = root / "oracle.json"
        write_json(oracle, [row])
        docker(["run", "--rm", "--platform", "linux/amd64",
                "-v", "/var/run/docker.sock:/var/run/docker.sock",
                "--mount", f"type=bind,source={directory},target=/evidence",
                "--mount", f"type=bind,source={oracle},target=/private/oracle.json,readonly",
                "-w", "/evidence", controller, "python", "-m", "swebench.harness.run_evaluation",
                "--dataset_name", "/private/oracle.json", "--instance_ids", row["instance_id"],
                "--predictions_path", "/evidence/prediction.json", "--namespace", "swebench",
                "--instance_image_tag", image_tag,
                "--run_id", run_id, "--max_workers", "1", "--cache_level", "instance",
                "--timeout", str(timeout)], log)
    result = collect_verdict(directory, run_id, row["instance_id"])
    result.update(controller_image_id=controller, swebench_version="3.0.17", run_id=run_id)
    image = f"{image_repo}:{image_tag}"
    if digest:
        result["pinned_instance_image"] = f"{image_repo}@{digest}"
    if instance_config:
        result["instance_image_id"] = instance_config
        return result
    inspect = subprocess.run(["docker", "image", "inspect", image, "--format", "{{json .RepoDigests}}"],
                             text=True, stdout=subprocess.PIPE, stderr=log)
    if inspect.returncode == 0:
        result["instance_image_digests"] = json.loads(inspect.stdout)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--instance", required=True)
    parser.add_argument("--patch", type=Path)
    parser.add_argument("--out", type=Path, required=True, help="New directory for this grading attempt.")
    parser.add_argument("--timeout", type=int, default=1800, help="Official per-instance test timeout, seconds.")
    parser.add_argument("--parquet", type=Path, help="Optional local pinned dataset copy.")
    parser.add_argument("--repo-cache", type=Path, help="Local Git repository holding the exact buggy commit.")
    parser.add_argument("--backend", choices=("auto", "official", "source"),
                        default=os.environ.get("SW403_GRADE_BACKEND", "auto"))
    parser.add_argument("--target-image", default="sw403-benchmark-agent:1",
                        help="Historical project environment for the source-snapshot backend.")
    parser.add_argument("--controls-only", action="store_true", help="Calibrate the source backend on base and gold.")
    parser.add_argument("--controls", type=Path, help="Reuse saved, validated source-backend controls.")
    parser.add_argument("--image-cache", type=Path, default=os.environ.get("SW403_IMAGE_CACHE"),
                        help="Keep verified compressed layers here and unload each case after grading. "
                             "Also configurable through the SW403_IMAGE_CACHE environment variable.")
    args = parser.parse_args()
    if bool(args.patch) == args.controls_only or (args.controls and args.controls_only):
        parser.error("Supply either --patch or --controls-only.")
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    if (manifest["dataset"], manifest["revision"], manifest["parquet_sha256"]) != (DATASET, REVISION, SHA256):
        parser.error("Manifest is for a different benchmark snapshot.")
    entries = [task for task in manifest["instances"] if task["instance_id"] == args.instance]
    if len(entries) != 1 or args.timeout <= 0:
        parser.error("Specify exactly one assigned instance and a positive timeout.")
    patch_bytes = args.patch.read_bytes() if args.patch else b""
    patch = patch_bytes.decode("utf-8")
    directory = args.out.resolve()
    directory.mkdir(parents=True, exist_ok=False)
    if args.patch:
        write_json(directory / "prediction.json", [{
            "instance_id": args.instance, "model_name_or_path": MODEL_KEY, "model_patch": patch
        }])
    with (directory / "grader.log").open("w", encoding="utf-8") as log:
        try:
            if not patch and not args.controls_only:
                log.write("SWE-bench treats an empty candidate patch as unresolved and skips its tests.\n")
                result = {"status": "empty_patch", "resolved": False, "evidence": "grader.log"}
            else:
                row = next(row for row in load_rows(args.parquet) if row["instance_id"] == args.instance)
                if any(entries[0][key] != row[key] for key in BLIND_COLUMNS):
                    raise ValueError("The manifest task differs from the pinned dataset.")
                use_source = (args.backend == "source" or args.controls_only or args.controls or
                              (args.backend == "auto" and insufficient_docker_space(args.instance)))
                if use_source:
                    with tempfile.TemporaryDirectory(dir=directory) as temp:
                        grader = build_controller(Path(temp), log)
                    result = source_grade(row, patch, directory, args.timeout, args.repo_cache,
                                          args.target_image, grader, args.controls, args.controls_only)
                else:
                    result = official_grade(row, patch, directory, args.timeout, log, args.image_cache)
        except (OSError, subprocess.SubprocessError, ValueError, StopIteration, KeyError) as exc:
            log.write(f"{type(exc).__name__}: {exc}\n")
            result = {"status": "grader_error", "resolved": None, "evidence": "grader.log"}
    result.update(instance_id=args.instance, patch_sha256=hashlib.sha256(patch_bytes).hexdigest(),
                  dataset_revision=REVISION)
    write_json(directory / "grade.json", result)
    print(json.dumps(result))
    return 2 if result["resolved"] is None and result["status"] != "controls_validated" else 0


if __name__ == "__main__":
    sys.exit(main())
