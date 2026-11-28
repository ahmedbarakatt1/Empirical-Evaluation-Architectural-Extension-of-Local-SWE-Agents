# Text tool-call decoder

This Track B prototype addresses one observed interface failure. A local model can emit an entire tool request as plain JSON text or inside a JSON code fence. OpenHands receives an ordinary assistant message in that case and has no structured action to execute. The proxy supplies an OpenAI-compatible tool call when the selected function and its arguments validate against the tools declared on that request. The baseline and ablation records determine its effect on issue resolution.

## Decision rule

The proxy examines a successful, nonstreaming chat completion with one assistant choice and a normal stop reason. The entire text must be a single JSON object with exactly `name` and `arguments`. A single JSON-labelled code fence may surround that object. A unique declared function must match the name and any forced tool choice. Arguments must be a JSON object with declared top-level keys and satisfy the function's JSON Schema. Schema validation uses a local registry. It rejects duplicate JSON keys, unknown functions, ambiguous text, incorrect types and incomplete calls.

A repair replaces the text with one function call and changes the choice's finish reason. Its ID is reproducible for the same request and response. Token usage and other completion fields come from upstream. The audit records `repaired_bare_tool_call` or `repaired_fenced_tool_call` for the respective forms. The proxy forwards an ineligible response body byte-for-byte. A chunked completion can pass through the decoder. Streaming requests, requests without a bounded content length, compressed responses and completions larger than 1 MiB pass through. The proxy never executes a tool. OpenHands retains control of dispatch.

An assistant can intentionally present a tool-shaped example in exactly the accepted syntax. The proxy cannot infer that intent from the envelope alone. The evaluation therefore uses autonomous issue prompts and checks subsequent actions in the trajectory.

## Offline checks

The suite replays the measured `add` smoke output. It also reconstructs a single-choice envelope around the assistant text at line 3 of three baseline trajectories. The Django editor command violates the SDK's command enumeration. The fenced SymPy editor view request and the bare editor view request from Click-3678 both validate. These checks exercise interface decoding without running a model or a tool.

The fixture `fixtures/file_editor_schema.json` is the JSON Schema exported from the installed OpenHands SDK 1.64.1 worker. The file editor definition from the Django system event was restored with `FileEditorAction` and `FileEditorObservation`, then exported via `FileEditorTool.to_openai_tool(add_security_risk_prediction=True)`. Actual proxy requests always use their own tool declarations.

From the repository root, build the base LiteLLM image with the main setup instructions, then run the offline tests.

```powershell
docker compose -f harness/docker-compose.yml -f intervention/docker-compose.yml build intervention
docker run --rm --network none --read-only -e PYTHONDONTWRITEBYTECODE=1 -v "${PWD}:/lab:ro" --entrypoint python sw403-tool-repair:prototype -m unittest discover -s /lab/intervention -v
```

## Ablation service

The overlay exposes `http://intervention:8080/v1` only on the internal experiment network. It forwards to the same `http://litellm:4000/v1` service as the baseline. The image reuses the dependencies in the experiment's LiteLLM image. A selected ablation can start it with the following command.

```powershell
docker compose -f harness/docker-compose.yml -f intervention/docker-compose.yml up -d intervention
```

Each inspected call produces one JSON decision record on stdout with its timestamp and SHA-256 hashes. For repaired responses, the record identifies both the original and replacement bodies. Request or response content and authorization headers are excluded. Compose rotates logs at 4 MiB and retains three files. Preserve the decision records with the corresponding run before log rotation.
