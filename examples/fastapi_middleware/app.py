"""Use ASGI middleware to send a compressed JSON body to a FastAPI route."""

import json

from fastapi import FastAPI, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from tokenpak import HeuristicEngine


def record_sizes(headers: MutableHeaders, before: int, after: int) -> None:
    headers["X-TokenPak-Original-Tokens"] = str(before)
    headers["X-TokenPak-Compressed-Tokens"] = str(after)
    headers["X-TokenPak-Savings-Pct"] = str(int((1 - after / before) * 100) if before else 0)


class TokenPakMiddleware:
    """Buffer a JSON request once and rewrite only the configured prompt fields."""

    def __init__(
        self, app: ASGIApp, compress_fields: list[str] | None = None, min_tokens: int = 50
    ):
        self.app = app
        self.engine = HeuristicEngine()
        self.compress_fields = set(
            ["prompt", "query"] if compress_fields is None else compress_fields
        )
        self.min_tokens = min_tokens

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope["method"] not in ("POST", "PUT")
            or scope["path"] == "/demo/compress"
            or "application/json" not in Headers(scope=scope).get("content-type", "").lower()
        ):
            await self.app(scope, receive, send)
            return

        raw = await Request(scope, receive).body()
        before = after = 0
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError):
            # Replay the original bytes for the framework's validation handler.
            body = None

        if isinstance(body, dict):
            try:
                before, after, changed = await run_in_threadpool(self._compress_fields, body)
            except ValueError as exc:
                await JSONResponse({"detail": str(exc)}, status_code=422)(scope, receive, send)
                return
            if changed:
                raw = json.dumps(body).encode()
                scope = {**scope, "headers": list(scope["headers"])}
                MutableHeaders(scope=scope)["content-length"] = str(len(raw))

        # BaseHTTPMiddleware can replay a cached original body. Deliver the
        # new bytes at the ASGI boundary so handlers and headers agree.
        sent = False

        async def replay() -> Message:
            nonlocal sent
            if sent:
                return await receive()
            sent = True
            return {"type": "http.request", "body": raw, "more_body": False}

        async def report(message: Message) -> None:
            if message["type"] == "http.response.start" and before:
                record_sizes(MutableHeaders(scope=message), before, after)
            await send(message)

        await self.app(scope, replay, report)

    def _compress_fields(self, body: dict) -> tuple[int, int, bool]:
        before = after = 0
        changed = False
        for key in self.compress_fields:
            value = body.get(key)
            if isinstance(value, str):
                tokens = len(value) // 4
                before += tokens
                if tokens >= self.min_tokens:
                    body[key] = self.engine.compact(value)
                    changed |= body[key] != value
                after += len(body[key]) // 4
        return before, after, changed


app = FastAPI(title="TokenPak FastAPI Middleware Demo", version="1.0.0")


app.add_middleware(TokenPakMiddleware, compress_fields=["prompt", "query"])


@app.exception_handler(RequestValidationError)
async def handle_request_validation_error(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    try:
        return await request_validation_exception_handler(request, exc)
    except (TypeError, ValueError, RecursionError):
        return JSONResponse(
            status_code=422,
            content={
                "detail": [
                    {"loc": ["body"], "msg": "Request validation failed", "type": "value_error"}
                ]
            },
        )


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class CompletionRequest(BaseModel):
    prompt: str
    model: str = "gpt-4o"
    max_tokens: int = 1000


class SearchRequest(BaseModel):
    query: str
    top_k: int = 10


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@app.post("/v1/completions")
async def create_completion(request: CompletionRequest):
    """
    Completion endpoint — prompt is compressed by middleware before reaching here.
    Check X-TokenPak-* headers on response to see savings.
    """
    return {
        "received_prompt_tokens": len(request.prompt) // 4,
        "prompt_preview": request.prompt[:200] + "..."
        if len(request.prompt) > 200
        else request.prompt,
        "model": request.model,
        "note": "Prompt was compressed by TokenPak middleware. Check X-TokenPak-* headers.",
    }


@app.post("/v1/search")
async def search(request: SearchRequest):
    """Search endpoint — query is compressed before reaching here."""
    return {
        "received_query_tokens": len(request.query) // 4,
        "query_preview": request.query[:100],
        "top_k": request.top_k,
    }


@app.get("/health")
async def health():
    return {"status": "ok", "middleware": "TokenPakMiddleware active"}


# ---------------------------------------------------------------------------
# Demo: standalone compression endpoint (no middleware needed)
# ---------------------------------------------------------------------------

_demo_engine = HeuristicEngine()


class DemoRequest(BaseModel):
    text: str


@app.post("/demo/compress")
async def demo_compress(request: DemoRequest, response: Response):
    """Direct compression endpoint for testing."""
    original = request.text
    try:
        compressed = await run_in_threadpool(_demo_engine.compact, original)
    except ValueError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=422)
    orig_tokens = len(original) // 4
    comp_tokens = len(compressed) // 4
    record_sizes(response.headers, orig_tokens, comp_tokens)
    return {
        "original_tokens": orig_tokens,
        "compressed_tokens": comp_tokens,
        "savings_pct": round((1 - comp_tokens / orig_tokens) * 100) if orig_tokens > 0 else 0,
        "compressed": compressed,
    }


if __name__ == "__main__":
    import uvicorn

    print("Starting FastAPI + TokenPak middleware...")
    print("API docs: http://localhost:8000/docs")
    print("Try: POST /demo/compress with {'text': 'your verbose text here'}")
    uvicorn.run(app, host="127.0.0.1", port=8000)
