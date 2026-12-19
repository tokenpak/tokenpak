"""HTTP endpoints for writing usage receipts to the active profile."""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from datetime import datetime, timezone
from math import isfinite as _isfinite
from pathlib import Path
from typing import Annotated as _Annotated
from typing import Any, BinaryIO, List, Optional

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

from tokenpak.vault import _entries

# Preserve explicit path injection while following runtime profile changes.
_DEFAULT_DIRECTORY = _entries.directory()
VAULT_ENTRIES_DIR = _DEFAULT_DIRECTORY


def _directory() -> Path:
    if VAULT_ENTRIES_DIR is not _DEFAULT_DIRECTORY:
        return VAULT_ENTRIES_DIR
    return _entries.directory()


def _write_entry(entry: dict[str, Any], stream: BinaryIO | None = None) -> str:
    if stream is not None:
        return _entries.write_line(entry, stream)
    return _entries.append(entry, _directory())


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

    @field_validator("tokens", "cost", mode="before")
    @classmethod
    def _numeric_input(cls, value: Any) -> Any:
        if isinstance(value, (str, bool)):
            raise ValueError("expected a JSON number")
        return value

    @field_validator("tokens", mode="before")
    @classmethod
    def _integer_input(cls, value: Any) -> Any:
        if isinstance(value, float) and _isfinite(value):
            raise ValueError("tokens must be an integer")
        return value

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
        _entries.validate(self.model_dump())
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
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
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


def _save(entries: List[Entry]) -> IngestResponse:
    status, result = _entries.save(
        (entry.model_dump() for entry in entries), _directory(), _write_entry
    )
    if status != 200:
        raise HTTPException(status_code=status, detail=result)
    return IngestResponse(**result)


@router.post("/ingest", response_model=IngestResponse)
def ingest_single(entry: Entry) -> IngestResponse:
    """Ingest a single usage entry."""
    return _save([entry])


@router.post("/ingest/batch", response_model=IngestResponse)
def ingest_batch(entries: List[Entry]) -> IngestResponse:
    """Ingest a batch of usage entries."""
    if not entries:
        raise HTTPException(status_code=400, detail="entries list is empty")
    if len(entries) > _entries.MAX_ENTRIES:
        raise HTTPException(status_code=400, detail="batch too large (max 1000)")
    return _save(entries)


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
