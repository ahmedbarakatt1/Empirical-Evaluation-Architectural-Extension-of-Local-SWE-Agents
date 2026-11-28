"""Sample four SWE-bench Lite test cases without revealing the grading oracle.

Requires Python 3.10+ and pyarrow==20.0.0. With no --output, writes JSON to stdout.
"""

import argparse
import hashlib
import io
import json
import sys
from pathlib import Path
from urllib.request import urlopen

import pyarrow.parquet as parquet

DATASET = "princeton-nlp/SWE-bench_Lite"
REVISION = "6ec7bb89b9342f664a54a6e0a6ea6501d3437cc2"
SHA256 = "7a21f37b8bc179c7db5beeb14e88ac538ba283455c776e6b2535bbfb6e3551b4"
SOURCE = f"https://huggingface.co/datasets/{DATASET}/resolve/{REVISION}/data/test-00000-of-00001.parquet"
BLIND_COLUMNS = ["instance_id", "repo", "base_commit", "problem_statement"]


def load_rows(local_file=None, columns=None):
    if local_file is None:
        with urlopen(SOURCE, timeout=90) as response:
            content = response.read()
    else:
        content = Path(local_file).read_bytes()
    if hashlib.sha256(content).hexdigest() != SHA256:
        raise ValueError("Dataset SHA256 differs from the pinned SWE-bench Lite release.")
    table = parquet.read_table(io.BytesIO(content), columns=columns)
    if table.num_rows != 300 or len(set(table["instance_id"].to_pylist())) != 300:
        raise ValueError("Expected 300 unique test cases in the SWE-bench Lite snapshot.")
    return table.to_pylist()


def sample(university_id, rows):
    if not university_id or university_id != university_id.strip() or "\0" in university_id:
        raise ValueError("Pass the University ID exactly, without surrounding whitespace.")
    seed = university_id.encode("utf-8")

    def ordering(row):
        # Sorting a seeded hash of each ID avoids reliance on input order or Python's RNG version.
        instance = row["instance_id"]
        digest = hashlib.sha256(seed + b"\0" + instance.encode("utf-8")).digest()
        return digest, instance

    instances = []
    for row in sorted(rows, key=ordering)[:4]:
        task = {field: row[field] for field in BLIND_COLUMNS}
        task["repo_url"] = f"https://github.com/{task['repo']}"
        instances.append(task)
    return {
        "dataset": DATASET,
        "revision": REVISION,
        "split": "test",
        "parquet_sha256": SHA256,
        "population": len(rows),
        "sampling": "First four by SHA256(UTF8(university_id) || 0x00 || UTF8(instance_id)), ascending",
        "seed_sha256": hashlib.sha256(seed).hexdigest(),
        "instances": instances,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--university-id", required=True, help="Literal University ID, keeping leading zeroes.")
    parser.add_argument("--output", type=Path, help="Write a new manifest here. Defaults to stdout.")
    parser.add_argument("--parquet", type=Path, help="Optional local copy of the pinned Parquet file.")
    args = parser.parse_args()
    manifest = sample(args.university_id, load_rows(args.parquet, BLIND_COLUMNS))
    document = json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"
    if args.output is None:
        sys.stdout.buffer.write(document.encode("utf-8"))
    elif args.output.is_file() and args.output.read_text(encoding="utf-8") == document:
        return
    else:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(document)


if __name__ == "__main__":
    main()
