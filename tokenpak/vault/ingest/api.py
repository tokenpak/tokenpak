"""tokenpak/agent/ingest/api.py

Phase 5A: Ingest API
====================
Provides HTTP endpoints for agents to write usage entries into the vault index.

Endpoints:
  POST /ingest        — ingest a single entry
  POST /ingest/batch  — ingest a list of entries

Storage:
  ~/vault/.tokenpak/entries/YYYY-MM-DD.jsonl  (append-only, one entry per line)
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from math import isfinite as _isfinite
from pathlib import Path
from typing import Annotated as _Annotated
from typing import Any, List, Optional, cast

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import AfterValidator as _AfterValidator
from pydantic import BaseModel, Field, field_validator
from pydantic import BeforeValidator as _BeforeValidator
from pydantic import FiniteFloat as _FiniteFloat
from pydantic import TypeAdapter as _TypeAdapter
from pydantic import model_validator as _model_validator

from tokenpak import _paths

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Storage helpers
# ---------------------------------------------------------------------------

VAULT_ENTRIES_DIR = Path(
    os.path.expanduser(os.environ.get("TOKENPAK_ENTRIES_DIR", str(_paths.write_home() / "entries")))
)


def _entries_file(date_str: Optional[str] = None) -> Path:
    """Return path to today's (or given date's) JSONL file."""
    if date_str is None:
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    VAULT_ENTRIES_DIR.mkdir(parents=True, exist_ok=True)
    return VAULT_ENTRIES_DIR / f"{date_str}.jsonl"


def _write_entry(entry: dict[str, Any]) -> str:
    """Append a single entry to the JSONL file, return its id."""
    import uuid

    entry_id = entry.setdefault("id", str(uuid.uuid4()))
    date_str = None
    # Use timestamp date if provided, else today
    ts = entry.get("timestamp")
    if ts:
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            date_str = dt.strftime("%Y-%m-%d")
        except Exception:
            pass
    path = _entries_file(date_str)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")
        f.flush()
        os.fsync(f.fileno())
    logger.debug("Wrote entry %s to %s", entry_id, path)
    return cast(str, entry_id)


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------


def _require_utf8(value: str) -> str:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("Input must be UTF-8 encodable") from None
    return value


_Utf8String = _Annotated[str, _AfterValidator(_require_utf8)]

# Keep the existing nonnegative check first, including its error for -Infinity.
_nonnegative_cost = _TypeAdapter(_Annotated[float, Field(ge=0.0)])
_EntryCost = _Annotated[_FiniteFloat, _BeforeValidator(_nonnegative_cost.validate_python)]


def _validate_entry_field(path: str, value: Any) -> None:
    stack = [(path, value)]
    while stack:
        path, value = stack.pop()
        if isinstance(value, str):
            try:
                _require_utf8(value)
            except ValueError:
                raise ValueError(f"{path} must be UTF-8 encodable") from None
        elif isinstance(value, float) and not _isfinite(value):
            raise ValueError(f"{path} must be a finite number")
        elif isinstance(value, dict):
            for key, child in value.items():
                try:
                    _require_utf8(key)
                except ValueError:
                    label = f"{path} key" if path else "entry key"
                    raise ValueError(f"{label} must be UTF-8 encodable") from None
                stack.append((f"{path}.{key}" if path else key, child))
        elif isinstance(value, list):
            stack.extend((f"{path}[{index}]", child) for index, child in enumerate(value))


class Entry(BaseModel):
    """A single ingest entry from an agent."""

    model: _Utf8String = Field(..., description="Model name (e.g. claude-haiku)")
    tokens: int = Field(..., ge=0, description="Total tokens used")
    cost: _EntryCost = Field(..., ge=0.0, description="Cost in USD")
    timestamp: _Utf8String = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(),
        description="ISO 8601 timestamp",
    )
    agent: Optional[_Utf8String] = Field(None, description="Agent name (optional)")
    provider: Optional[_Utf8String] = Field(None, description="Provider (optional)")
    session_id: Optional[_Utf8String] = Field(None, description="Session id (optional)")
    extra: Optional[dict[str, Any]] = Field(None, description="Additional metadata")

    @field_validator("timestamp")
    @classmethod
    def _validate_ts(cls, v: str) -> str:
        try:
            datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError(f"Invalid ISO 8601 timestamp: {v!r}")
        return v

    model_config = {"extra": "allow"}

    @_model_validator(mode="after")
    def _validate_nested_fields(self) -> Entry:
        _validate_entry_field("extra", self.extra)
        _validate_entry_field("", self.model_extra)
        return self


class IngestResponse(BaseModel):
    status: str = "ok"
    ids: List[str]


class ErrorResponse(BaseModel):
    status: str = "error"
    detail: str


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------


class _IngestRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        route_handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await route_handler(request)
            except RequestValidationError as exc:
                try:
                    try:
                        return await request_validation_exception_handler(request, exc)
                    except ValueError:
                        # Retry with the standard fields when JSON cannot echo the input.
                        detail = [
                            {key: error[key] for key in ("loc", "msg", "type")}
                            for error in exc.errors()
                        ]
                        return JSONResponse(status_code=422, content={"detail": detail})
                except (KeyError, TypeError, ValueError, RecursionError):
                    return JSONResponse(
                        status_code=422,
                        content={
                            "detail": [{"loc": [], "type": "value_error", "msg": "Invalid request"}]
                        },
                    )

        return handle


router = APIRouter(tags=["ingest"], route_class=_IngestRoute)


@router.post("/ingest", response_model=IngestResponse)
def ingest_single(entry: Entry) -> IngestResponse:
    """Ingest a single usage entry."""
    try:
        data = entry.model_dump()
        entry_id = _write_entry(data)
        return IngestResponse(status="ok", ids=[entry_id])
    except Exception as exc:
        logger.exception("Failed to write ingest entry: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


@router.post("/ingest/batch", response_model=IngestResponse)
def ingest_batch(entries: List[Entry]) -> IngestResponse:
    """Ingest a batch of usage entries."""
    if not entries:
        raise HTTPException(status_code=400, detail="entries list is empty")
    if len(entries) > 1000:
        raise HTTPException(status_code=400, detail="batch too large (max 1000)")
    ids = []
    errors = []
    for i, entry in enumerate(entries):
        try:
            data = entry.model_dump()
            entry_id = _write_entry(data)
            ids.append(entry_id)
        except Exception as exc:
            errors.append(f"entry[{i}]: {exc}")
    if errors and not ids:
        raise HTTPException(status_code=500, detail="; ".join(errors))
    return IngestResponse(status="ok", ids=ids)


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


def create_ingest_app(prefix: str = "") -> Any:
    """Create a standalone FastAPI app with ingest + query routes."""
    from fastapi import FastAPI

    app = FastAPI(
        title="TokenPak API",
        version="5.0.0",
        description="Phase 5A+5B: Agent usage data ingest and query",
    )
    app.include_router(router, prefix=prefix)

    # Mount Phase 5B query router if available
    try:
        from tokenpak.telemetry.query.api import router as query_router

        app.include_router(query_router, prefix=prefix)
    except ImportError:
        pass

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "service": "tokenpak-ingest"}

    return app
