"""Decode the standalone and fenced JSON tool envelopes observed in local runs."""

import hashlib
import json
import re

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from referencing import Registry
from referencing.exceptions import Unresolvable


def strict_json(value):
    def object_from_pairs(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate JSON key")
        return result

    def reject_constant(value):
        raise ValueError("nonfinite JSON number")

    return json.loads(value, object_pairs_hook=object_from_pairs, parse_constant=reject_constant)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def decode(request, response, request_hash):
    """Return (replacement bytes or None, audit reason). None preserves the wire body."""
    if request.get("stream") or request.get("tool_choice") == "none":
        return None, "tools_disabled_or_streaming"
    response_format = request.get("response_format") or {}
    if not isinstance(response_format, dict) or response_format.get("type", "text") != "text":
        return None, "structured_answer_requested"
    choices = response.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        return None, "ambiguous_choices"
    choice = choices[0]
    msg = choice.get("message")
    if not isinstance(msg, dict) or msg.get("role") != "assistant" or choice.get("finish_reason") != "stop":
        return None, "ineligible_completion"
    if msg.get("tool_calls") or msg.get("function_call") or msg.get("refusal"):
        return None, "existing_call_or_refusal"
    content = msg.get("content")
    if not isinstance(content, str):
        return None, "no_tool_envelope"
    envelope = content.strip()
    if envelope.startswith("{"):
        form = "bare"
    else:
        match = re.fullmatch(r"```json[ \t]*\r?\n(.*?)\r?\n```", envelope, re.DOTALL)
        if not match:
            return None, "no_tool_envelope"
        form = "fenced"
        envelope = match.group(1)
    try:
        call = strict_json(envelope)
    except (ValueError, RecursionError):
        return None, "invalid_envelope"
    if (not isinstance(call, dict) or set(call) != {"name", "arguments"}
            or not isinstance(call["name"], str) or not isinstance(call["arguments"], dict)):
        return None, "invalid_envelope"
    tools = request.get("tools")
    if not isinstance(tools, list):
        return None, "undeclared_tool"
    allowed = [t["function"] for t in tools if isinstance(t, dict) and t.get("type") == "function"
               and isinstance(t.get("function"), dict) and t["function"].get("name") == call["name"]]
    if len(allowed) != 1:
        return None, "undeclared_or_duplicate_tool"
    tool_choice = request.get("tool_choice", "auto")
    if tool_choice not in ("auto", "required", None) and tool_choice != {
            "type": "function", "function": {"name": call["name"]}}:
        return None, "tool_choice_mismatch"
    schema = allowed[0].get("parameters")
    if (not isinstance(schema, dict) or schema.get("type") != "object"
            or not isinstance(schema.get("properties", {}), dict)
            or schema.get("$schema", Draft202012Validator.META_SCHEMA["$id"]) != Draft202012Validator.META_SCHEMA["$id"]):
        return None, "unsupported_schema"
    args = call["arguments"]
    if not args.keys() <= schema.get("properties", {}).keys():
        return None, "undeclared_argument"
    try:
        Draft202012Validator.check_schema(schema)
        # The empty registry has no remote retrieval mechanism.
        validator = Draft202012Validator(schema, registry=Registry(),
                                         format_checker=Draft202012Validator.FORMAT_CHECKER)
        if not validator.is_valid(args):
            return None, "invalid_arguments"
        arguments = json.dumps(args, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    except (SchemaError, Unresolvable, ValueError, RecursionError):
        return None, "unusable_schema_or_value"
    identity = json.dumps([request_hash, response.get("id"), call["name"], arguments]).encode()
    tool_call = {"id": "call_" + digest(identity)[:24], "type": "function",
                 "function": {"name": call["name"], "arguments": arguments}}
    message = {**msg, "content": None, "tool_calls": [tool_call]}
    accepted = {**choice, "message": message, "finish_reason": "tool_calls"}
    output = json.dumps({**response, "choices": [accepted]}, ensure_ascii=True, allow_nan=False).encode()
    return output, f"repaired_{form}_tool_call"
