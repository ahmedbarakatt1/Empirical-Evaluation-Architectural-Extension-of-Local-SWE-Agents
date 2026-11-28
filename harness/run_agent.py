"""Run one blind OpenHands attempt. Grade its patch separately with held-out tests."""

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from urllib.request import urlopen
from datetime import datetime, timezone
from pathlib import Path


MODELS = {16384: 'sw403-16k', 32768: 'sw403-32k'}
PUBLIC_FIELDS = ('instance_id', 'repo', 'base_commit', 'problem_statement')
EVIDENCE = ('events.jsonl', 'candidate.patch', 'metrics.json')

# Runs inside the same one-shot container after its three files appear. This
# checks both ends of git's output pipe, including the writer inherited by git.
CHECK_EVIDENCE = '''
import hashlib, json, os, subprocess, sys
from pathlib import Path

files = [Path('/artifacts') / name for name in ('events.jsonl', 'candidate.patch', 'metrics.json')]
targets = {str(path) for path in files}
for fd in Path('/proc').glob('[0-9]*/fd/*'):
    try:
        target = os.readlink(fd)
    except (FileNotFoundError, PermissionError, ProcessLookupError):
        continue
    if target in targets:
        sys.exit(1)

hashes = {}
for path in files:
    with path.open('rb') as stream:
        hashes[path.name] = hashlib.file_digest(stream, 'sha256').hexdigest()
with subprocess.Popen(['git', '-C', '/home/agent/work', 'diff', '--cached', '--binary',
                       '--full-index', '--no-ext-diff', sys.argv[1], '--'],
                      stdout=subprocess.PIPE) as diff:
    patch_hash = hashlib.file_digest(diff.stdout, 'sha256').hexdigest()
    if diff.wait() != 0 or patch_hash != hashes['candidate.patch']:
        sys.exit(1)
stats = json.loads(files[2].read_text())
print(json.dumps({'sha256': hashes, 'sdk_execution_status': stats['execution_status'],
                  'worker_result': 0 if stats['error'] is None else 1}))
'''


def finalized_evidence(name, base):
    try:
        probe = subprocess.run(['docker', 'exec', '-i', name, '/usr/local/bin/python3.12', '-', base],
                               input=CHECK_EVIDENCE, text=True, capture_output=True, timeout=30)
        if probe.returncode == 0:
            return json.loads(probe.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        pass
    return None


def wait_for_job(process, name, artifacts, run, log):
    deadline = time.monotonic() + run['timeout_seconds']
    first_ready = None
    while process.poll() is None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            run['timed_out'] = True
            break
        try:
            return process.wait(timeout=min(10, remaining))
        except subprocess.TimeoutExpired:
            pass
        if not all((artifacts / filename).is_file() for filename in EVIDENCE):
            continue
        if first_ready is None:
            first_ready = time.monotonic()
            continue
        if time.monotonic() - first_ready < 15:
            continue
        receipt = finalized_evidence(name, run['task']['base_commit'])
        if receipt is not None and process.poll() is None:
            receipt['verified_utc'] = datetime.now(timezone.utc).isoformat()
            receipt['reason'] = 'Evidence files closed and candidate reproduced from the frozen Git index.'
            run['shutdown_receipt'] = receipt
            break
    if process.poll() is None:
        grace = '30' if run['timed_out'] else '5'
        subprocess.run(['docker', 'stop', '--time', grace, name], stdout=log, stderr=log)
    return process.wait(timeout=60)


def public_task(path):
    raw = json.loads(path.read_text(encoding='utf-8-sig'))
    task = {key: raw[key] for key in PUBLIC_FIELDS}
    if not all(isinstance(value, str) and value.strip() for value in task.values()):
        raise ValueError('Every public task field must be a nonempty string')
    if not re.fullmatch(r'[\w.-]+/[\w.-]+', task['repo'], flags=re.ASCII):
        raise ValueError('repo must be a GitHub owner/name')
    if not re.fullmatch(r'[0-9a-f]{40}', task['base_commit']):
        raise ValueError('base_commit must be a complete lowercase Git SHA')
    return task


def prepare_checkout(inputs, task, cache, log):
    dest = inputs / 'base.git'
    url = cache.resolve().as_uri() if cache else f'https://github.com/{task["repo"]}.git'
    sha = task['base_commit']
    git = ['git', '-C', str(dest)]
    commands = [
        ['git', 'init', '--quiet', '--bare', str(dest)],
        [*git, 'fetch', '--quiet', '--no-tags', '--depth=1', url, sha],
        [*git, 'update-ref', 'refs/heads/buggy', sha],
        [*git, 'symbolic-ref', 'HEAD', 'refs/heads/buggy'],
    ]
    for command in commands:
        subprocess.run(command, stdout=log, stderr=log, check=True,
                       env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'})
    (dest / 'FETCH_HEAD').unlink(missing_ok=True)
    count = subprocess.check_output([*git, 'rev-list', '--all', '--count'], text=True).strip()
    if count != '1':
        raise ValueError(f'Base-only checkout shows {count} visible commits')


def execute(args):
    task = public_task(args.task)
    if args.max_iterations < 1 or args.timeout < 1:
        raise ValueError('Time and iteration budgets must be positive')
    network = json.loads(subprocess.check_output(['docker', 'network', 'inspect', 'sw403-jobs']))
    if not network[0]['Internal']:
        raise ValueError('sw403-jobs must be an internal Docker network')
    image_id = subprocess.check_output(['docker', 'image', 'inspect', '--format', '{{.Id}}', args.image],
                                       text=True).strip()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    config = dict(task=task, model=MODELS[args.context], base_url=args.base_url,
                  context=args.context, max_iterations=args.max_iterations,
                  system_prompt_profile=args.prompt_profile,
                  max_output_tokens=160 if args.prompt_profile == 'compact' else 512)
    # Record the local server's actual alias digest whenever its loopback port is exposed.
    digest = None
    try:
        with urlopen('http://127.0.0.1:11434/api/tags', timeout=3) as response:
            tags = json.load(response)['models']
        digest = next((entry['digest'] for entry in tags
                       if entry['name'].split(':')[0] == config['model']), None)
    except (OSError, ValueError, KeyError):
        pass
    run = {**config, 'instance_id': task['instance_id'], 'image_id': image_id,
           'ollama_digest': digest,
           'timeout_seconds': args.timeout, 'started_utc': datetime.now(timezone.utc).isoformat(),
           'timed_out': False, 'exit_code': None, 'error': None}
    name = 'sw403-job-' + uuid.uuid4().hex
    with tempfile.TemporaryDirectory(prefix='sw403-run-') as tmp, (out / 'agent.log').open('wb') as log:
        inputs = Path(tmp) / 'input'
        artifacts = Path(tmp) / 'artifacts'
        inputs.mkdir()
        artifacts.mkdir()
        inputs.chmod(0o755)
        artifacts.chmod(0o777)  # Dedicated output mount for the unprivileged container UID.
        try:
            prepare_checkout(inputs, task, args.repo_cache, log)
            public_job = inputs / 'job.json'
            public_job.write_text(json.dumps(config), encoding='utf-8')
            public_job.chmod(0o644)
            command = ['docker', 'run', '--name', name, '--network', 'sw403-jobs', '--init',
                       '--user', '10001:10001', '--cap-drop', 'ALL',
                       '--security-opt', 'no-new-privileges', '--pids-limit', '256',
                       '--memory', '3g', '--cpus', '2',
                       '--mount', f'type=bind,src={inputs},dst=/input,readonly',
                       '--mount', f'type=bind,src={artifacts},dst=/artifacts', image_id]
            started = time.monotonic()
            with subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT) as process:
                try:
                    run['exit_code'] = wait_for_job(process, name, artifacts, run, log)
                finally:
                    run['container_wall_seconds'] = time.monotonic() - started
        except Exception as exc:
            run['error'] = str(exc)
        finally:
            subprocess.run(['docker', 'rm', '-f', name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for filename in EVIDENCE:
                source = artifacts / filename
                if source.exists() and stat.S_ISREG(source.lstat().st_mode):
                    shutil.copyfile(source, out / filename)
            if 'shutdown_receipt' in run:
                for filename, expected in run['shutdown_receipt']['sha256'].items():
                    saved = out / filename
                    if saved.is_file():
                        with saved.open('rb') as evidence:
                            if hashlib.file_digest(evidence, 'sha256').hexdigest() == expected:
                                continue
                    run['error'] = f'Archived evidence hash differs for {filename}'
                    break
            run['ended_utc'] = datetime.now(timezone.utc).isoformat()
            (out / 'run.json').write_text(json.dumps(run, indent=2) + '\n', encoding='utf-8')
    if run['error']:
        print(run['error'], file=sys.stderr)
    result = run.get('shutdown_receipt', {}).get('worker_result', run['exit_code'])
    return 0 if result == 0 and not run['timed_out'] and not run['error'] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--task', required=True, type=Path, help='one JSON object with the four public task fields')
    parser.add_argument('--out', required=True, type=Path, help='fresh attempt directory (must not exist)')
    parser.add_argument('--context', required=True, type=int, choices=MODELS)
    parser.add_argument('--image', default='sw403-agent:1.64.1', help='agent image with optional task-specific test dependencies')
    parser.add_argument('--prompt-profile', choices=('stock', 'compact'), default='stock',
                        help='use the same system prompt profile across all formal arms')
    parser.add_argument('--max-iterations', type=int, default=12)
    parser.add_argument('--timeout', type=int, default=1200, help='container wall-clock seconds')
    parser.add_argument('--repo-cache', type=Path, help='optional local Git repo containing the specified base')
    parser.add_argument('--base-url', default='http://litellm:4000/v1', help='OpenAI-compatible proxy on sw403-jobs')
    return execute(parser.parse_args())


if __name__ == '__main__':
    raise SystemExit(main())
