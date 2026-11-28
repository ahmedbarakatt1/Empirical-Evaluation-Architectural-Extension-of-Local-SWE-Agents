"""Capture token-limit fields on two loopback HTTP hops. No model is contacted.

From the lab directory in PowerShell, run this with the frozen worker image:

Get-Content -Raw practice/token_limit/check.py | docker run --rm -i --network none --read-only --tmpfs /tmp -e HOME=/tmp -e OPENHANDS_SUPPRESS_BANNER=1 -e LITELLM_LOCAL_MODEL_COST_MAP=True -e DO_NOT_TRACK=1 -e PYTHONDONTWRITEBYTECODE=1 --entrypoint python sw403-agent:1.64.1 -

The first stub passes the decoded SDK request to the installed LiteLLM Router.
The second records its outbound fields and returns a fixed response in memory.
observed.json is the probe's stdout. Worker diagnostics go to stderr.
"""

import asyncio
import json
import os
import sys
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.metadata import version
from threading import Thread

class Receiver(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        fields = ("model", "max_tokens", "max_completion_tokens", "max_output_tokens")
        self.server.capture.update({key: request[key] for key in fields if key in request})
        if self.server.router is None:
            body = json.dumps({
                "id": "chatcmpl-echo", "object": "chat.completion", "created": 1,
                "model": "sw403-16k", "choices": [{"index": 0, "finish_reason": "stop",
                "message": {"role": "assistant", "content": "offline"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }).encode()
        else:
            reply = asyncio.run(self.server.router.acompletion(**request))
            body = reply.model_dump_json().encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def listen(server, router=None):
    server.capture = {}
    server.router = router
    Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_port}/v1"


def run():
    from litellm import Router
    from openhands.sdk import LLM
    from openhands.sdk.llm import Message, TextContent

    bind = ("127.0.0.1", 0)
    with ThreadingHTTPServer(bind, Receiver) as backend, ThreadingHTTPServer(bind, Receiver) as frontend:
        params = {"model": "openai/sw403-16k", "api_base": listen(backend), "api_key": "local-only"}
        router = Router(model_list=[{"model_name": "sw403-16k", "litellm_params": params}], num_retries=0)
        llm = LLM(usage_id="issue-agent", model="openai/sw403-16k", base_url=listen(frontend, router),
                  api_key="local-only", temperature=0, max_input_tokens=16384, max_output_tokens=160,
                  api_mode="chat", native_tool_calling=True, num_retries=0, input_cost_per_token=0,
                  output_cost_per_token=0, timeout=30, stream=False)
        try:
            llm.completion(messages=[Message(role="user", content=[TextContent(text="offline transport check")])])
        finally:
            frontend.shutdown()
            backend.shutdown()
    expected = {"model": "sw403-16k", "max_completion_tokens": 160}
    assert frontend.capture == backend.capture == expected, (frontend.capture, backend.capture)
    return {
        "observed_at_utc": datetime.now(timezone.utc).isoformat(),
        "openhands_sdk_version": version("openhands-sdk"), "litellm_version": version("litellm"),
        "sdk_to_router": frontend.capture, "router_to_ollama_stub": backend.capture,
        "inspected_fields": ["model", "max_tokens", "max_completion_tokens", "max_output_tokens"],
        "source_references": {
            "sdk_chat_options": "https://github.com/OpenHands/software-agent-sdk/blob/v1.64.1/openhands-sdk/openhands/sdk/llm/options/chat_options.py#L31-L45",
            "litellm_router": "https://github.com/BerriAI/litellm/blob/v1.108.3/litellm/router.py",
            "ollama_request_fields": "https://github.com/ollama/ollama/blob/v0.9.6/openai/openai.go#L84-L98",
            "ollama_num_predict_mapping": "https://github.com/ollama/ollama/blob/v0.9.6/openai/openai.go#L483-L485",
        },
    }


if __name__ == "__main__":
    # SDK and Router loggers can bind stdout during import. Keep the JSON stream clean.
    with os.fdopen(os.dup(sys.stdout.fileno()), "w") as output:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        print(json.dumps(run(), indent=2), file=output)
