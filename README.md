# SW403 · Local SWE agent evaluation

This working repository records an AI-assisted experiment for Ahmed Barakat, University ID `202200168`. Commits attributed to Codex identify the tooling it prepared. The assignment requires the student's own interpretation and writing, disclosure of AI use, a course-sheet repository claim and a frozen submission tag.

## Measured results

| Arm | Resolved | Runs with a tool action | Total actions | Nonempty patches | Prompt / output tokens | Mean agent seconds |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 16K baseline | 0/8 | 0/8 | 0 | 0 | 21,792 / 460 | 121.3 |
| 32K baseline | 0/8 | 0/8 | 0 | 0 | 21,792 / 460 | 34.1 |
| 16K with proxy | 0/8 | 6/8 | 9 | 1 | 55,680 / 1,206 | 105.8 |

The two baselines returned identical assistant text on every paired issue. The proxy converted nine responses into native actions. The one patch added an unrelated database configuration file in Click 3578. Every independently graded issue remained unresolved. Mean steps to successful resolution is undefined. The SDK requested 160 output tokens, but this Ollama release honored its 512-token model default. A treatment completion reached that default. The different arm order and changing host load limit interpretation of latency.

Read the [IEEE evidence report](report/report.pdf), [per-attempt measurements](analysis/runs.csv), [failure taxonomy](analysis/failure_taxonomy.csv), and [raw evidence](results/). The [token limit replay](practice/token_limit/observed.json) documents the version-specific request-field mismatch.

## Task population

The four SWE-bench Lite instances come from one pinned snapshot of 300 test instances. The sampler hashes the literal ID and each instance ID, sorts the resulting 256-bit keys, and takes the first four. This is reproducible across runtimes and dataset row orders. The original problem statements are passed verbatim. One SymPy issue includes a suggested code change in the original prompt, which matters when interpreting performance on that case.

| Track | ID | Problem |
| --- | --- | --- |
| SWE-bench | django__django-13660 | Name visibility in functions supplied to the Django shell |
| SWE-bench | sympy__sympy-24213 | Dimensional equivalence when adding quantities |
| SWE-bench | sympy__sympy-22005 | Detecting polynomial systems with infinitely many solutions |
| SWE-bench | psf__requests-3362 | Unicode decoding in streamed response content |
| Click | click-3578 | Issue reports a required choice appearing optional. Held-out tests check duplicate brackets on optional Choice and DateTime arguments. |
| Click | click-3653 | ANSI escapes in confirmation prompts |
| Click | click-3678 | Parameters named `help` interfere with option handling |
| Click | click-3902 | Help formatter breaks options at a hyphen |

The live-track manifest records each linked issue, merge date, first-parent SHA and changed test paths. The selection date is 28 November 2026. The course registration sheet has not been verified. The two manifest files contain the precise prompts and immutable revision identifiers.

## Experimental design

| Component | Observed configuration |
| --- | --- |
| Host | Dell G15 5510, Intel Core i5-10500H (6 cores / 12 threads), 16,944,734,208 bytes RAM |
| Graphics | NVIDIA GeForce GTX 1650, 4,096 MiB VRAM. Ollama reports CPU execution for these runs. |
| Container runtime | Docker Desktop 4.35.1, Engine 27.3.1, Compose 2.29.7; VM memory 8,211,582,976 bytes |
| Agent | OpenHands SDK and tools 1.64.1, LiteLLM 1.108.3, Ollama 0.9.6 |
| Base model | Qwen2.5-Coder 1.5B, Q4_K_M, registry SHA-256 `d7372fd828518a4d38b1eb196c673c31a85f2ed302b3d1e406c4c2d1b64a0668` |
| Ollama 16K alias | `bb7b04af403878798469a829e9fcfdd95c9859e1c43b5e2a5f1bb983b560a5bf` |
| Ollama 32K alias | `7eb2fb8cc95f6866b860639010a163be630d017bd12e13d32b2ba3ff67ee73b8` |

```mermaid
flowchart LR
  P[Buggy commit + issue] --> A[OpenHands SDK in Docker]
  A -->|OpenAI API| L[LiteLLM]
  A -. treatment .-> M[Middleware]
  M --> L
  L --> O[Local Ollama / Qwen2.5-Coder]
  O -->|tool request| A
  A --> R[Raw SDK events + Git patch]
  R --> G[Independent grader in Docker]
  T[Held-out regressions] --> G
  G --> E[Verdict and test logs]
```

Option B compares 16,384 and 32,768 context tokens using the same 1.5B model. Both use native tools, temperature 0, model seed 403, a 160-token request limit per formal completion (512-token model ceiling), 12 agent iterations and a 1,200-second container time limit. The treatment arm pairs against the 16K baseline. Each arm has one attempt per issue. Dispatch is sequential within each arm. The 32K arm reverses task order. Retrieval, image building and independent grading are outside the reported agent latency. The budget is deliberately modest for the local 4 GiB GPU / CPU-class setup.

The agent receives an internally networked container, a depth-one checkout and four public task fields. Hidden regression patches, maintainer fixes and official benchmark grading data stay in the evaluator. A Git diff against the supplied base includes tracked changes and newly created files. SDK events, token counters, latency and the candidate patch are captured before independent grading.

The separate stock-prompt pilot exposed a 15,851-character SDK system prompt before the tool schemas on a CPU-only server. All formal arms use the same compact SDK prompt, fixed before the first scored attempt. The stock pilot is excluded from their timing, tokens and Pass@1.

## Setup and execution

Use PowerShell with Docker Desktop in Linux-container mode, Git, the GitHub CLI, Python 3.10+ and PyArrow 20.0.0. Run these from this repository. The CLI needs read access to public GitHub repositories for manifest refresh. Model and OCI downloads require internet access during setup.

```powershell
python -m pip install pyarrow==20.0.0
python manifests/sample_benchmark.py --university-id 202200168 --output manifests/assigned_instances.json
python manifests/cache_bases.py --out .cache
python manifests/prepare_click.py --as-of 2026-11-28 --output .cache/click-refresh.json
git clone https://github.com/pallets/click.git .cache/click
./harness/start_ollama.ps1
docker compose -f harness/docker-compose.yml --profile build-agent build agent litellm
docker compose -f harness/docker-compose.yml up -d litellm
docker build -f harness/Dockerfile.click -t sw403-click-tests:1 harness
docker build -f manifests/Dockerfile.benchmark -t sw403-benchmark-agent:1 manifests
```

For a single issue, the included public pilot task can exercise the full local path.

```powershell
python harness/run_agent.py --task practice/pilot_task.json --context 16384 --repo-cache .cache/click --out .cache/pilot
python harness/grade_click.py --manifest manifests/live_repo_manifest.json --instance click-3578 --repo-cache .cache/click --patch .cache/pilot/candidate.patch --out .cache/pilot/grading
```

Use a fresh output directory for a new experiment. An existing attempt is detected and kept intact. Independent grading can resume from its saved patch. If setup fails before any model response, retain the setup diagnostics separately and repair the environment before enrolling the task.

```powershell
python harness/run_eval.py --arm baseline-16k --cache-root .cache --image-map manifests/worker_images.json --out .cache/reproduction
python harness/run_eval.py --arm baseline-32k --cache-root .cache --image-map manifests/worker_images.json --out .cache/reproduction
python analysis/parse_trajectories.py --results .cache/reproduction --out .cache/baseline-analysis
```

The selected intervention handles a single bare or fenced JSON tool call whose arguments match the declared schema. The baseline evidence and selection decision are recorded in [the ablation decision](intervention/selection.md). Service setup and replay checks are in [the intervention directory](intervention/README.md). Each treatment attempt includes its own proxy decision log.

```powershell
docker compose -f harness/docker-compose.yml -f intervention/docker-compose.yml up -d --build intervention
python harness/run_eval.py --arm intervention-16k --cache-root .cache --image-map manifests/worker_images.json --out .cache/reproduction
python analysis/parse_trajectories.py --results .cache/reproduction --out .cache/reproduction-analysis
```

To reproduce the published summaries from the saved evidence, run the following in a fresh output directory. The qualitative reviews apply to these specific trajectories.

```powershell
python analysis/parse_trajectories.py --results results --out .cache/audit --reviews analysis/baseline_review.csv --reviews analysis/intervention_review.csv
python report/build_tables.py --analysis .cache/audit --out report/tables.tex
tectonic report/report.tex
```

On a host with limited Docker storage, the benchmark grader supports `--backend source` (or `SW403_GRADE_BACKEND=source`). This path uses the pinned official test directives and log parser on a shallow source snapshot with a frozen Python 3.8 test environment. It requires a buggy-base failure and a gold pass before scoring a nonempty candidate. The backend and control evidence are recorded with each verdict. A verified compressed image cache can reside on another drive when using the canonical instance-image backend. On this machine, base checkouts are under `../.runtime/benchmark-bases`, Click is under `../.work/click`, and passing `--benchmark-cache ../.runtime/benchmark-bases --cache-root ../.work` reuses them.

## Scoring and review

All twelve formal SWE-bench patches were empty and received an unresolved verdict under the official empty-prediction convention, without launching hidden tests. The separate Django calibration exercised held-out fail-to-pass and pass-to-pass cases. For nonempty benchmark patches, the grader supports the canonical instance harness or the calibrated source backend. The Click grader checks regression sensitivity on the buggy base and on the maintainer's production changes. It then applies the candidate's package changes to the base with the same held-out tests. Resolution requires the full default suite to exit successfully and every test that passed on the gold control to pass on the candidate. The repository's default pytest configuration deselects opt-in stress cases. Its platform-specific skips remain visible in JUnit XML.

An SDK `ActionEvent` counts as one step. A tool observation does not increment this count. `mean_steps_resolved` uses only resolved attempts. The all-attempt mean reports its observed denominator. Token counts come from SDK usage, and wall time covers issue delivery through the end of the agent loop. Pass@1 is calculated only when the entire planned arm has a verdict. A grading outage produces an unknown value. An independently graded empty patch can legitimately fail.

The analysis tool writes a row for every scheduled attempt, raw step references for automatic failure signals, and fields for individual review. Check the signal against the issue and surrounding events. A reproduced exception can be evidence of successful localization. To merge reviewed classifications, rerun the parser with `--reviews path/to/reviewed.csv` and a fresh output path. The paired comparison reports gains, losses and percentage-point differences on matching IDs.

## References

- [OpenHands Software Agent SDK](https://github.com/OpenHands/software-agent-sdk)
- [Ollama model parameters](https://docs.ollama.com/modelfile)
- [LiteLLM OpenAI-compatible endpoint](https://docs.litellm.ai/docs/providers/openai_compatible)
- [SWE-bench official evaluation guide](https://www.swebench.com/SWE-bench/guides/evaluation/)
- [Frozen SWE-bench Lite dataset](https://huggingface.co/datasets/princeton-nlp/SWE-bench_Lite/tree/6ec7bb89b9342f664a54a6e0a6ea6501d3437cc2)
- [Click repository](https://github.com/pallets/click)
