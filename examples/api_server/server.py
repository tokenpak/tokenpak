# SPDX-License-Identifier: Apache-2.0
"""Local text and conversation compression demo. No model requests are made."""

import hashlib
import os
import sys
import threading
import time
from typing import Literal, Optional

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from tokenpak import HeuristicEngine
from tokenpak.cache.volatile_cache import VolatileCache
from tokenpak.compression.engines.base import CompactionHints

# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------

app = FastAPI(
    title="TokenPak Compression Example",
    description="Returns compressed prompts and approximate token counts for inspection",
    version="1.0.0",
)

engine = HeuristicEngine()
cache = VolatileCache(ttl=300)  # Cache compressed results for 5 min

# Track stats
stats = {"requests": 0, "tokens_saved": 0, "cache_hits": 0}
_stats_lock = threading.Lock()


@app.exception_handler(RequestValidationError)
async def handle_request_validation(request: Request, exc: RequestValidationError) -> JSONResponse:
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


class CompressRequest(BaseModel):
    text: str
    target_tokens: Optional[int] = Field(None, strict=True, gt=0, lt=2**53)
    cache: bool = True
    strategy: Literal["heuristic", "conservative", "aggressive"] = "heuristic"
    preserve_code: bool = True
    preserve_structure: bool = True


class CompressResponse(BaseModel):
    original_text: str
    compressed_text: str
    original_tokens: int
    compressed_tokens: int
    savings_pct: float
    cache_hit: bool
    elapsed_ms: float


class Message(BaseModel):
    model_config = ConfigDict(extra="allow")
    role: str = Field(min_length=1)
    content: str


class ConversationCompressRequest(BaseModel):
    messages: list[Message]
    keep_recent: int = Field(3, strict=True, ge=0, lt=2**53)
    target_tokens: int = Field(4000, strict=True, gt=0, lt=2**53)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@app.get("/health")
def health():
    """Health check endpoint."""
    return {"status": "ok", "stats": get_stats()}


@app.post("/compress", response_model=CompressResponse)
def compress_text(req: CompressRequest):
    """
    Compress a single text block.

    Returns the compressed version with token counts and savings percentage.
    """
    if not req.text.strip():
        raise HTTPException(status_code=400, detail="text cannot be empty")

    start = time.perf_counter()
    # Every output-affecting option participates in the key.
    if req.cache:
        cache_key = hashlib.sha256(req.model_dump_json(exclude={"cache"}).encode()).hexdigest()
        compressed = cache.get(cache_key)
    else:
        compressed = None
    cache_hit = compressed is not None
    if compressed is None:
        hints = CompactionHints(
            target_tokens=req.target_tokens or 1000,
            keep_headers=req.preserve_structure,
            keep_code_blocks=req.preserve_code,
            aggressive=req.strategy == "aggressive",
            preserve_last_n_sentences=int(req.strategy == "conservative"),
        )
        try:
            compressed = engine.compact(req.text, hints)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if req.cache:
            cache.set(cache_key, compressed)

    elapsed_ms = (time.perf_counter() - start) * 1000

    original_tokens = engine.estimate_tokens(req.text)
    compressed_tokens = engine.estimate_tokens(compressed)
    savings = max(0.0, 1 - compressed_tokens / original_tokens)

    with _stats_lock:
        stats["requests"] += 1
        stats["cache_hits"] += int(cache_hit)
        stats["tokens_saved"] += max(0, original_tokens - compressed_tokens)

    return CompressResponse(
        original_text=req.text,
        compressed_text=compressed,
        original_tokens=original_tokens,
        compressed_tokens=compressed_tokens,
        savings_pct=round(savings * 100, 1),
        cache_hit=cache_hit,
        elapsed_ms=round(elapsed_ms, 2),
    )


@app.post("/compress/conversation")
def compress_conversation(req: ConversationCompressRequest):
    """
    Compress a conversation history to fit a token budget.

    Keeps recent turns intact, compresses older turns.
    """
    messages = req.messages
    if not messages:
        raise HTTPException(status_code=400, detail="messages cannot be empty")

    estimates = [engine.estimate_tokens(m.content) for m in messages]
    total_before = sum(estimates)
    # Keep original positions (including mid-conversation system instructions).
    turns = [i for i, m in enumerate(messages) if m.role != "system"]
    split = max(0, len(turns) - req.keep_recent * 2)
    older, recent = turns[:split], turns[split:]
    remaining = req.target_tokens - (total_before - sum(estimates[i] for i in older))
    if remaining < len(older):
        raise HTTPException(422, "target_tokens cannot fit required messages. Reduce keep_recent.")

    result = [m.model_dump() for m in messages]

    # Short messages and complete code examples get first use of their allocation.
    # Unused capacity goes to the remaining messages instead of being discarded.
    def order(i: int) -> tuple[bool, int]:
        content = messages[i].content
        return ("```" not in content and "~~~" not in content, estimates[i])

    for count, i in enumerate(sorted(older, key=order)):
        pending = len(older) - count
        is_prose, size = order(i)
        cap = remaining // pending if is_prose else remaining - pending + 1
        target = min(cap, max(50, size // 2)) if is_prose else cap
        try:
            text = engine.compact(messages[i].content, CompactionHints(target_tokens=target))
        except ValueError as exc:
            raise HTTPException(422, detail=str(exc)) from exc
        result[i]["content"] = text
        remaining -= engine.estimate_tokens(text)

    total_after = req.target_tokens - remaining
    with _stats_lock:
        stats["requests"] += 1
        stats["tokens_saved"] += max(0, total_before - total_after)
    return {
        "messages": result,
        "stats": {
            "original_tokens": total_before,
            "compressed_tokens": total_after,
            "savings_pct": round(max(0, 1 - total_after / max(1, total_before)) * 100, 1),
            "turns_compressed": len(older),
            "turns_kept_intact": len(recent),
        },
    }


@app.get("/stats")
def get_stats():
    """Return compression statistics."""
    with _stats_lock:
        return stats.copy()


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import uvicorn

    print("Starting TokenPak compression server on http://localhost:8000")
    print("API docs: http://localhost:8000/docs")
    uvicorn.run(app, host="127.0.0.1", port=8000)
