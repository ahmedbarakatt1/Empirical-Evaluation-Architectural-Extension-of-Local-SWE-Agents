"""Local OpenAI-compatible Track B prototype. The upstream is the experiment's LiteLLM."""

import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from repair import decode, digest, strict_json

MAX_REQUEST = 4 * 1024 * 1024
MAX_COMPLETION = 1024 * 1024
HOP = {b"connection", b"keep-alive", b"proxy-authenticate", b"proxy-authorization", b"te",
       b"trailer", b"transfer-encoding", b"upgrade"}


def headers(raw, omit=()):
    remove = HOP | set(omit)
    for name, value in raw:
        if name.lower() == b"connection":
            remove.update(token.strip().lower() for token in value.split(b","))
    return [(name.lower(), value) for name, value in raw if name.lower() not in remove]


def audit(reason, request_hash, upstream=None, replacement=None):
    print(json.dumps({"utc": datetime.now(timezone.utc).isoformat(), "decision": reason,
                      "request_sha256": request_hash,
                      "upstream_sha256": digest(upstream) if upstream is not None else None,
                      "output_sha256": digest(replacement) if replacement is not None else None}),
          flush=True)


def passthrough(upstream, iterator, prefix=()):
    async def body():
        try:
            for chunk in prefix:
                yield chunk
            async for chunk in iterator:
                yield chunk
        finally:
            await upstream.aclose()

    result = StreamingResponse(body(), status_code=upstream.status_code)
    result.raw_headers = headers(upstream.headers.raw)
    return result


async def forward(request: Request):
    client = request.app.state.client
    # Preserve escaped paths and queries. The upstream origin is fixed at startup.
    target = httpx.URL(request.app.state.upstream).copy_with(
        raw_path=request.scope["raw_path"] + (b"?" + request.scope["query_string"]
                                              if request.scope["query_string"] else b""))
    length = request.headers.get("content-length", "")
    inspect = (request.method == "POST" and request.url.path == "/v1/chat/completions"
               and length.isdecimal() and int(length) <= MAX_REQUEST
               and request.headers.get("content-encoding", "identity").lower() == "identity")
    request_hash = None
    payload = None
    if inspect:
        raw = await request.body()
        request_hash = digest(raw)
        try:
            payload = strict_json(raw)
        except (ValueError, RecursionError):
            pass
        inspect = isinstance(payload, dict) and not payload.get("stream") and bool(payload.get("tools"))
        content = raw
    elif request.method in {"GET", "HEAD"} and not length and "transfer-encoding" not in request.headers:
        content = None
    else:
        content = request.stream()
    omit = (b"host", b"accept-encoding") if inspect else (b"host",)
    outgoing = headers(request.headers.raw, omit)
    if inspect:
        outgoing.append((b"accept-encoding", b"identity"))
    try:
        sent = client.build_request(request.method, target, headers=outgoing, content=content)
        upstream = await client.send(sent, stream=True)
    except httpx.RequestError as exc:
        audit("upstream_timeout" if isinstance(exc, httpx.TimeoutException) else "upstream_unavailable", request_hash)
        return JSONResponse({"error": {"message": "Local inference upstream unavailable."}},
                            status_code=504 if isinstance(exc, httpx.TimeoutException) else 502)
    stream = upstream.aiter_raw()
    if (not inspect or upstream.status_code != 200 or
            "application/json" not in upstream.headers.get("content-type", "").lower() or
            upstream.headers.get("content-encoding", "identity").lower() != "identity"):
        if request_hash:
            audit("passthrough", request_hash)
        return passthrough(upstream, stream)

    chunks, size = [], 0
    try:
        async for piece in stream:
            chunks.append(piece)
            size += len(piece)
            if size > MAX_COMPLETION:
                audit("completion_over_limit", request_hash)
                return passthrough(upstream, stream, chunks)
    except httpx.RequestError:
        await upstream.aclose()
        audit("incomplete_upstream_response", request_hash)
        return JSONResponse({"error": {"message": "Incomplete response from local upstream."}}, status_code=502)
    await upstream.aclose()
    original = b"".join(chunks)
    replacement = None
    try:
        data = strict_json(original)
        if isinstance(data, dict):
            replacement, reason = decode(payload, data, request_hash)
        else:
            reason = "invalid_response"
    except (ValueError, RecursionError):
        reason = "invalid_response"
    audit(reason, request_hash, original, replacement)
    result = Response(original if replacement is None else replacement, status_code=upstream.status_code)
    # Content length and representation validators describe bytes and must track a repair.
    if replacement is None:
        result.raw_headers = headers(upstream.headers.raw)
    else:
        result.raw_headers += headers(upstream.headers.raw, (b"content-length", b"etag", b"content-md5",
                                                              b"digest", b"content-digest", b"repr-digest"))
    return result


def create_app(upstream="http://litellm:4000", transport=None):
    @asynccontextmanager
    async def lifespan(app):
        async with httpx.AsyncClient(timeout=httpx.Timeout(630, connect=5), transport=transport,
                                     follow_redirects=False, trust_env=False) as client:
            app.state.client = client
            yield

    app = Starlette(routes=[Route("/v1/{path:path}", forward, methods=["GET", "POST", "HEAD"])],
                    lifespan=lifespan)
    app.state.upstream = upstream
    return app


app = create_app()
