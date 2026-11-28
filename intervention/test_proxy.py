"""Offline replay of the measured smoke and unmodified HTTP forwarding controls."""

import copy
import io
import json
import pathlib
import unittest
from contextlib import redirect_stdout

import httpx
from starlette.testclient import TestClient

from proxy import MAX_COMPLETION, create_app
from repair import decode, digest


def request_fixture():
    return {"model": "sw403-16k", "messages": [{"role": "user", "content": "Call the add function with a=2 and b=3."}],
            "tools": [{"type": "function", "function": {"name": "add", "description": "Add two integers.",
                      "parameters": {"type": "object", "properties": {"a": {"type": "integer"},
                                                                      "b": {"type": "integer"}},
                                     "required": ["a", "b"]}}}]}


def smoke():
    file = pathlib.Path(__file__).resolve().parents[1] / "practice" / "environment.json"
    record = json.loads(file.read_text(encoding="utf-8"))["native_tool_smoke"]
    return {"id": "smoke-replay", "model": record["model"], "choices": [record["completion"]],
            "usage": record["usage"]}


class PrototypeTests(unittest.TestCase):
    def test_measured_editor_outputs(self):
        here = pathlib.Path(__file__).resolve().parent
        root = here.parent
        schema = json.loads((here / "fixtures/file_editor_schema.json").read_text(encoding="utf-8"))
        tools = [{"type": "function", "function": {"name": "file_editor", "parameters": schema}}]
        for case, expected in (("django__django-13660", "invalid_arguments"),
                               ("sympy__sympy-24213", "repaired_fenced_tool_call"),
                               ("click-3678", "repaired_bare_tool_call")):
            with self.subTest(case=case):
                path = root / "results/baseline-16k" / case / "events.jsonl"
                event = json.loads(path.read_text(encoding="utf-8").splitlines()[2])
                self.assertEqual((event["kind"], event["source"]), ("MessageEvent", "agent"))
                parts = event["llm_message"]["content"]
                self.assertEqual([part["type"] for part in parts], ["text"])
                response = {"choices": [{"finish_reason": "stop", "message":
                            {"role": "assistant", "content": parts[0]["text"]}}]}
                result, decision = decode({"tools": tools}, response, "replay")
                self.assertEqual(decision, expected)
                self.assertEqual(result is None, expected == "invalid_arguments")
                if case == "click-3678":
                    original = json.loads(parts[0]["text"])
                    call = json.loads(result)["choices"][0]["message"]["tool_calls"][0]["function"]
                    self.assertEqual(call["name"], original["name"])
                    self.assertEqual(json.loads(call["arguments"]), original["arguments"])

    def test_real_smoke_replayed(self):
        response = smoke()
        original = copy.deepcopy(response)
        body, decision = decode(request_fixture(), response, "fixture")
        self.assertEqual(decision, "repaired_fenced_tool_call")
        result = json.loads(body)
        choice = result["choices"][0]
        call = choice["message"]["tool_calls"][0]
        self.assertEqual(choice["finish_reason"], "tool_calls")
        self.assertIsNone(choice["message"]["content"])
        self.assertEqual(call["function"]["name"], "add")
        self.assertEqual(json.loads(call["function"]["arguments"]), {"a": 2, "b": 3})
        self.assertEqual(result["usage"], {"prompt_tokens": 183, "completion_tokens": 35, "total_tokens": 218})
        self.assertEqual(response, original)
        self.assertEqual(decode(request_fixture(), response, "fixture")[0], body)
        self.assertIsNone(decode(request_fixture(), result, "fixture")[0])

    def test_fail_closed_controls(self):
        text = smoke()["choices"][0]["message"]["content"]
        for name, content in {
            "extra prose": "Consider this example.\n" + text, "ordinary code": "```python\nadd(2, 3)\n```",
            "different function": text.replace('"add"', '"subtract"'), "unknown argument": text.replace('"a":', '"z":'),
            "wrong type": text.replace('"a": 2', '"a": true'), "missing required": text.replace('"a": 2,', ''),
            "duplicate key": text.replace('"a": 2', '"a": 1, "a": 2'), "two fences": text + "\n" + text,
            "bare with prose": '{"name":"add","arguments":{"a":2,"b":3}} Use that.',
            "bare preceded by prose": 'Example: {"name":"add","arguments":{"a":2,"b":3}}',
            "two bare objects": '{"name":"add","arguments":{"a":2,"b":3}}{}',
            "extra envelope key": '{"name":"add","arguments":{"a":2,"b":3},"example":true}',
            "bare invalid argument": '{"name":"add","arguments":{"a":2,"b":false}}',
            "bare duplicate argument": '{"name":"add","arguments":{"a":2,"a":3,"b":3}}',
        }.items():
            with self.subTest(name=name):
                reply = smoke()
                reply["choices"][0]["message"]["content"] = content
                self.assertIsNone(decode(request_fixture(), reply, "fixture")[0])
        for field, value in (("stream", True), ("tool_choice", "none"), ("response_format", {"type": "json_object"}),
                             ("tool_choice", {"type": "function", "function": {"name": "other"}})):
            self.assertIsNone(decode({**request_fixture(), field: value}, smoke(), "fixture")[0])
        params = request_fixture()
        params["tools"][0]["function"]["parameters"]["properties"]["a"] = {"$ref": "https://invalid.example/spec"}
        self.assertIsNone(decode(params, smoke(), "fixture")[0])

    def test_http_forwarding(self):
        payload = request_fixture()
        input_bytes = json.dumps(payload).encode()
        original = json.dumps(smoke(), indent=2).encode()
        wire = {"body": original, "status": 200, "type": "application/json"}
        forwarded = []

        async def upstream(request):
            forwarded.append((request.url, request.headers, await request.aread()))
            return httpx.Response(wire["status"], headers={"content-type": wire["type"], "etag": '"raw"',
                                  "connection": "x-hop", "x-hop": "remove", "x-proof": "keep"},
                                  stream=httpx.ByteStream(wire["body"]))

        log = io.StringIO()
        with redirect_stdout(log), TestClient(create_app(transport=httpx.MockTransport(upstream))) as client:
            headers = {"authorization": "Bearer SECRET_SENTINEL", "content-type": "application/json"}
            result = client.post("/v1/chat/completions?test=a%2Fb", content=input_bytes, headers=headers)
            self.assertEqual(result.json()["choices"][0]["finish_reason"], "tool_calls")
            self.assertEqual(result.json()["usage"], smoke()["usage"])
            self.assertNotIn("etag", result.headers)
            self.assertEqual(int(result.headers["content-length"]), len(result.content))
            self.assertNotIn("x-hop", result.headers)
            self.assertEqual(result.headers["x-proof"], "keep")
            url, sent_headers, sent_body = forwarded[0]
            self.assertEqual(str(url), "http://litellm:4000/v1/chat/completions?test=a%2Fb")
            self.assertEqual(sent_headers["authorization"], headers["authorization"])
            self.assertEqual(sent_body, input_bytes)
            for name, status, media, data, req in (
                    ("upstream error", 503, "application/json", b'{"error":"busy"}', payload),
                    ("stream", 200, "text/event-stream", b"data: [DONE]\n\n", {**payload, "stream": True}),
                    ("invalid", 200, "application/json", b"not json", payload),
                    ("oversize", 200, "application/json", b"x" * (MAX_COMPLETION+1), payload),
                    ("tools disabled", 200, "application/json", original, {**payload, "tool_choice": "none"})):
                with self.subTest(name=name):
                    wire.update(body=data, status=status, type=media)
                    reply = client.post("/v1/chat/completions", json=req, headers=headers)
                    self.assertEqual(reply.status_code, status)
                    self.assertEqual(reply.content, data)
                    self.assertEqual(reply.headers["etag"], '"raw"')
        lines = [json.loads(line) for line in log.getvalue().splitlines()]
        self.assertEqual(lines[0]["request_sha256"], digest(input_bytes))
        self.assertEqual(lines[0]["upstream_sha256"], digest(original))
        self.assertEqual(lines[0]["output_sha256"], digest(result.content))
        self.assertNotIn("SECRET_SENTINEL", log.getvalue())
        self.assertNotIn("Call the add function", log.getvalue())


if __name__ == "__main__":
    unittest.main()
