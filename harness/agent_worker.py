"""Run once inside the job container. The only task input is a shallow base and its issue."""

import json
import os
import signal
import subprocess
import time
import traceback
from importlib.metadata import version
from pathlib import Path

from openhands.sdk import LLM, Agent, Conversation, Tool
from openhands.sdk.security.confirmation_policy import NeverConfirm
from openhands.tools.file_editor import FileEditorTool
from openhands.tools.terminal import TerminalTool


OUTPUT = Path('/artifacts')
WORK = Path('/home/agent/work')
COMPACT_PROMPT = (
    'You are OpenHands, an autonomous software engineer inside a disposable repository checkout. '
    'Use the available tools to inspect the code and run a test that demonstrates the reported defect. '
    'Make a focused source change, rerun the relevant tests and leave the patch in the worktree. '
    'Read each tool result before choosing the next action. Call the finish tool when done and report '
    'which tests you ran and any remaining failures.'
)


def git(*args, **kwargs):
    return subprocess.run(['git', *args], check=True, **kwargs)


def run():
    job = json.loads(Path('/input/job.json').read_text())
    task = job['task']
    # The read-only host mount has a different UID. The child git-upload-pack
    # reads the agent user's protected config when cloning via file://.
    git('config', '--global', '--add', 'safe.directory', '/input/base.git')
    git('clone', '--quiet', '--no-tags', '--depth', '1', 'file:///input/base.git', str(WORK))
    git('remote', 'remove', 'origin', cwd=WORK)
    head = git('rev-parse', 'HEAD', cwd=WORK, capture_output=True, text=True).stdout.strip()
    if head != task['base_commit']:
        raise ValueError(f'Checkout {head} differs from requested {task["base_commit"]}')
    os.chdir(WORK)
    llm = LLM(usage_id='issue-agent', model='openai/' + job['model'],
              base_url=job['base_url'], api_key='local-only', temperature=0,
              max_input_tokens=job['context'], max_output_tokens=job['max_output_tokens'],
              api_mode='chat', native_tool_calling=True, num_retries=0,
              input_cost_per_token=0, output_cost_per_token=0, timeout=600, stream=False)
    paths = [WORK / 'src', WORK] if (WORK / 'src').is_dir() else [WORK]
    env = {'PYTHONPATH': os.pathsep.join(map(str, paths))}
    target_python = Path('/opt/target-python/bin')
    if target_python.is_dir():
        env['PATH'] = str(target_python) + os.pathsep + os.environ['PATH']
    terminal = Tool(name=TerminalTool.name, params={'env': env})
    prompt = COMPACT_PROMPT if job.get('system_prompt_profile') == 'compact' else None
    agent = Agent(llm=llm, tools=[terminal, Tool(name=FileEditorTool.name)], system_prompt=prompt)
    stats = {'sdk_version': version('openhands-sdk'), 'litellm_version': version('litellm'),
             'execution_status': 'error', 'prompt_tokens': None, 'completion_tokens': None,
             'wall_seconds': None, 'error': None}
    run_started = None
    conversation = None
    try:
        with (OUTPUT / 'events.jsonl').open('x', encoding='utf-8', buffering=1) as events:
            def record(event):
                events.write(event.model_dump_json() + '\n')

            conversation = Conversation(agent=agent, workspace=str(WORK), callbacks=[record],
                                        visualizer=None, max_iteration_per_run=job['max_iterations'])
            conversation.set_confirmation_policy(NeverConfirm())
            run_started = time.monotonic()
            conversation.send_message('Resolve the following issue in the checked-out repository. '
                                      'Inspect the relevant code, reproduce the defect, implement a fix, '
                                      'and run relevant tests. Leave your changes in the worktree.\n\n'
                                      + task['problem_statement'])
            conversation.run()
            stats['execution_status'] = conversation.state.execution_status.value
    except Exception as exc:
        stats['error'] = f'{type(exc).__name__}: {exc}'
        traceback.print_exc()
    finally:
        if run_started is not None:
            stats['wall_seconds'] = time.monotonic() - run_started
        if conversation is not None:
            sdk_metrics = conversation.conversation_stats.get_combined_metrics().model_dump(mode='json')
            stats['sdk_metrics'] = sdk_metrics
            if sdk_metrics['token_usages']:
                counts = sdk_metrics['accumulated_token_usage']
                stats['prompt_tokens'] = counts['prompt_tokens']
                stats['completion_tokens'] = counts['completion_tokens']
        (OUTPUT / 'metrics.json').write_text(json.dumps(stats, indent=2) + '\n')
        # Anchor to the supplied commit regardless of any commits/staging the agent performed.
        git('add', '-A', cwd=WORK)
        with (OUTPUT / 'candidate.patch').open('wb') as patch:
            git('diff', '--cached', '--binary', '--full-index', '--no-ext-diff', head, '--', cwd=WORK, stdout=patch)
        if conversation is not None:
            conversation.close()
    return 0 if stats['error'] is None else 1


if __name__ == '__main__':
    def stop(signum, frame):
        raise TimeoutError('Job wall-clock limit reached')

    signal.signal(signal.SIGTERM, stop)
    raise SystemExit(run())
