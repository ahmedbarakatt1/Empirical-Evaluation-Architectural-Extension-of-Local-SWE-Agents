"""Prepare the four public base commits for agent jobs and source-snapshot grading."""

import argparse
import json
import subprocess
import tempfile
from pathlib import Path


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--manifest", type=Path, default=Path(__file__).with_name("assigned_instances.json"))
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    for task in json.loads(args.manifest.read_text(encoding="utf-8"))["instances"]:
        dest = args.out / task["instance_id"]
        sha = task["base_commit"]
        if not dest.exists():
            with tempfile.TemporaryDirectory(dir=args.out) as temp:
                stage = Path(temp) / "base.git"
                subprocess.run(["git", "init", "--bare", "-q", str(stage)], check=True)
                git(stage, "fetch", "--quiet", "--depth=1", "--no-tags", task["repo_url"], sha)
                git(stage, "update-ref", "refs/heads/base", sha)
                git(stage, "symbolic-ref", "HEAD", "refs/heads/base")
                stage.rename(dest)
        if git(dest, "rev-parse", "HEAD") != sha or git(dest, "rev-list", "--all", "--count") != "1":
            raise ValueError(f"Existing cache does not match the pinned shallow base: {dest}")
        print(task["instance_id"], sha)


if __name__ == "__main__":
    main()
