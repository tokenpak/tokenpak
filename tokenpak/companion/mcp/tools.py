# SPDX-License-Identifier: Apache-2.0
"""MCP tool definitions and handlers.

Each tool is a (schema, handler) pair.  The server dispatches by name.
Adding a new tool = adding one entry to TOOLS + one handler function.

Design principle: tools are stateless functions that receive the shared
CompanionState and return a JSON-serializable result.  State mutation
goes through CompanionState methods so it's centralized and testable.
"""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path
from typing import Any, Callable, Optional

from ..config import CompanionConfig

# Default input-rate for cost estimation when no model hint is available.
# The input rate of Sonnet, as in the estimate of the hook without a model.
_COMPANION_DEFAULT_INPUT_RATE_USD_PER_MTOK = 3.0


def current_session_id() -> str:
    """Read the live session id from the run-dir marker written by the
    pre_send hook (session binding). The MCP server is a separate process
    from the hook, so this file is the only channel by which it learns the
    active session id. Returns "" if no marker exists yet."""
    from tokenpak.status.binding import current_session

    return current_session()


@dataclass
class CompanionState:
    """Shared mutable state for the MCP server process.

    Lives for the duration of the Claude Code session.  All tools receive
    this and can read/mutate it.
    """

    config: CompanionConfig = field(default_factory=CompanionConfig.from_env)
    call_count: int = 0
    session_id: str = ""
    transcript_path: str = ""

    # Lazy-initialized subsystems
    _budget_tracker: Any = None
    _journal_store: Any = None

    @property
    def budget_tracker(self) -> Any:
        if self._budget_tracker is None:
            from ..budget.tracker import BudgetTracker

            self._budget_tracker = BudgetTracker(
                db_path=self.config.journal_dir / "budget.db",
                daily_budget=self.config.budget_daily_usd,
            )
        return self._budget_tracker

    @property
    def journal_store(self) -> Any:
        if self._journal_store is None:
            from ..journal.store import JournalStore

            self._journal_store = JournalStore(
                db_path=self.config.journal_dir / "journal.db",
            )
        return self._journal_store


# ---------------------------------------------------------------------------
# Tool registry
# ---------------------------------------------------------------------------


@dataclass
class ToolDef:
    """MCP tool definition.

    ``core`` marks tools advertised under the ``lean`` companion profile.
    Tool schemas are re-sent to the model with every request, so the lean
    profile advertises only the tools whose value justifies that recurring
    cost; hooks and the CLI cover the rest out-of-band. Dispatch is never
    filtered — a call to an unadvertised tool still works.
    """

    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[[CompanionState, dict[str, Any]], str]
    core: bool = True


#: Largest file ``estimate_tokens`` reads for ``file_path``.
_ESTIMATE_FILE_MAX_BYTES = 16 * 1024 * 1024


def _read_estimate_file(file_path: str) -> str | dict[str, str]:
    """Read a regular file of at most :data:`_ESTIMATE_FILE_MAX_BYTES` as text.

    Returns the text, or an error dict: ``file_not_found``, ``not_a_file``
    for a directory, FIFO or device (opened without blocking, so a FIFO with
    no writer does not hang the companion), ``file_too_large``, or
    ``file_read_failed``, also for a database that this process has open: on
    POSIX, reading it as a file would drop the locks of SQLite on it. A process
    that cannot find out which files it has open reads none.
    """
    if os.name != "nt":
        from tokenpak import _paths

        try:
            info = os.stat(file_path)
            if (info.st_dev, info.st_ino) in _paths._open_here():
                return {"error": "file_read_failed", "detail": "in_use_by_tokenpak"}
        except FileNotFoundError:
            return {"error": "file_not_found", "detail": file_path}
        except (OSError, ValueError) as exc:
            return {"error": "file_read_failed", "detail": type(exc).__name__}
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(file_path, flags)
    except FileNotFoundError:
        return {"error": "file_not_found", "detail": file_path}
    except (OSError, ValueError) as exc:
        return {"error": "file_read_failed", "detail": type(exc).__name__}
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return {"error": "not_a_file", "detail": "file_path must name a regular file"}
        chunks: list[bytes] = []
        size = 0
        while size <= _ESTIMATE_FILE_MAX_BYTES:
            chunk = os.read(fd, min(1 << 20, _ESTIMATE_FILE_MAX_BYTES + 1 - size))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
    except OSError as exc:
        return {"error": "file_read_failed", "detail": type(exc).__name__}
    finally:
        os.close(fd)
    if size > _ESTIMATE_FILE_MAX_BYTES:
        return {
            "error": "file_too_large",
            "detail": f"file_path must be at most {_ESTIMATE_FILE_MAX_BYTES} bytes",
        }
    return b"".join(chunks).decode("utf-8", errors="replace")


def _handle_estimate_tokens(state: CompanionState, args: dict[str, Any]) -> str:
    """Estimate tokens via proxy /tpk/v1/tokens/estimate.

    A ``file_path`` is read here, in the companion process that the agent
    already runs as, and its text is sent. The proxy endpoint does not read
    files named by a request.
    """
    text = args.get("text", "")
    file_path = args.get("file_path", "")
    body: dict[str, Any] = {}
    if file_path:
        if not isinstance(file_path, str):
            return json.dumps(
                {"error": "invalid_file_path", "detail": "file_path must be a string"}
            )
        read = _read_estimate_file(file_path)
        if isinstance(read, dict):
            return json.dumps(read)
        body["text"] = read
        if not body["text"]:
            return json.dumps({"error": "missing_text", "detail": "the file is empty"})
    elif text:
        body["text"] = text
    else:
        return json.dumps({"error": "provide text or file_path"})

    status, resp = _proxy_post("/tpk/v1/tokens/estimate", body)
    if status == 0:
        return json.dumps(_proxy_transport_error(resp))
    if status >= 400:
        return json.dumps(resp)
    # Tool results persist in the conversation and are re-sent as input on
    # every later turn, so return only the fields an agent acts on. The
    # estimator disclosure stays (a heuristic count must not read as a
    # tokenizer count) but in compact form; the full response remains
    # available on the HTTP endpoint itself.
    compact: dict[str, Any] = {k: resp[k] for k in ("tokens", "chars") if k in resp}
    estimator = resp.get("estimator")
    if estimator == "chars-per-4-heuristic":
        compact["estimator"] = "chars/4-approx"
        compact["note"] = "install tokenpak[tokens] for tokenizer counts"
    elif estimator:
        compact["estimator"] = estimator
    return json.dumps(compact)


def _handle_estimate_tokens_legacy_unused(state: CompanionState, args: dict[str, Any]) -> str:
    """Legacy in-process estimator kept for reference; no longer registered."""
    text = args.get("text", "")
    file_path = args.get("file_path", "")
    if file_path:
        p = Path(file_path)
        if p.exists():
            text = p.read_text(errors="replace")
        else:
            return json.dumps({"error": f"File not found: {file_path}"})

    chars = len(text)
    try:
        from tokenpak.telemetry.tokens import count_tokens

        CHUNK = 100_000
        if chars <= CHUNK:
            tokens = count_tokens(text)
        else:
            tokens = sum(count_tokens(text[i : i + CHUNK]) for i in range(0, chars, CHUNK))
        method = "tiktoken"
    except Exception:
        tokens = chars // 4
        method = "heuristic (chars/4)"

    return json.dumps(
        {
            "tokens": tokens,
            "chars": chars,
            "method": method,
            "source": file_path or "inline text",
        },
        indent=2,
    )


def _handle_session_economics(state: CompanionState, args: dict[str, Any]) -> str:
    """Read-only deterministic trip-computer state via the proxy endpoint.

    Session selection: an explicit ``session_id`` argument wins; otherwise
    the state's bound session (refreshed from the active-session marker
    before each dispatch) is used; otherwise an empty id lets the proxy
    fall back to the latest completed ledger session. The response is
    validated against the shared contract before being returned, and the
    returned string is the canonical contract JSON — identical values to
    the status and dashboard surfaces by construction. This tool never
    calls a provider and never writes anything.
    """
    session_id = str(args.get("session_id", "") or "").strip()
    if not session_id:
        from tokenpak.status.binding import ENV

        if os.environ.get(ENV):
            session_id = current_session_id()
            if not session_id:
                return json.dumps(
                    {"error": "session_unbound", "detail": "waiting for this launch's session"}
                )
        else:
            session_id = state.session_id or current_session_id()
    body: dict[str, Any] = {}
    if session_id:
        body["session_id"] = session_id
    status, resp = _proxy_post("/v1/messages/session-economics", body)
    if status == 0:
        return json.dumps(_proxy_transport_error(resp))
    error = resp.get("error") if status == 503 and isinstance(resp, dict) else None
    if isinstance(error, dict) and error.get("type") == "session_economics_busy":
        return json.dumps(
            {"unavailable": True, "reason": "The proxy is busy. Do not ask again at once."}
        )
    if status >= 400:
        return json.dumps(resp)
    try:
        from tokenpak.core.contracts.session_economics import SessionEconomics

        return SessionEconomics.from_dict(resp).to_json()
    except Exception as exc:
        return json.dumps({"error": "invalid_session_economics_payload", "detail": str(exc)})


def _handle_check_budget(state: CompanionState, args: dict[str, Any]) -> str:
    """Check remaining budget via proxy /tpk/v1/budget."""
    status, body = _proxy_get("/tpk/v1/budget")
    if status == 0:
        return json.dumps(
            _proxy_transport_error(body, default_detail="is the tokenpak proxy running?")
        )
    if status >= 400:
        return json.dumps(body)
    # Honest-reporting (split-brain trust fix): the proxy only accounts for
    # traffic actually routed through the TokenPak value plane. A client routed
    # natively (e.g. provider-native caching, no TokenPak proxy in path) is NOT
    # counted here — so a low/zero figure must never be read as authoritative
    # total spend. Always attach an explicit scope note; never return a bare 0.
    if isinstance(body, dict):
        body = dict(body)
        body["_tokenpak_scope"] = (
            "Reflects ONLY traffic routed through the TokenPak value plane "
            "(proxy/companion). Natively-routed client traffic is NOT counted "
            "here; a low or zero figure does not mean low total spend. If this "
            "client is not routed through TokenPak, treat TokenPak accounting "
            "as unavailable for it."
        )
    return json.dumps(body, indent=2)


def _list_local_reroute_handoffs(limit: int = 10) -> tuple[list[dict[str, Any]], str]:
    """Compact metadata for saved Session Reroute Handoff Paks, and a note about older files."""
    try:
        from tokenpak.proxy._handoff_check import older_files, read_saved_handoffs
        from tokenpak.proxy.reroute import load_reroute_config

        hdir = load_reroute_config().resolved_handoff_dir()
    except Exception:
        return [], ""
    entries = list(islice(read_saved_handoffs(hdir), limit))
    text = ("seed_prompt", "pak", "pak_type")
    entries = [{k: v for k, v in item.items() if k not in text} for item in entries]
    return entries, older_files(hdir)


_NOT_SHOWN = "This Handoff Pak is not shown: "


def _load_local_reroute_handoff(target: str) -> Optional[str]:
    """Load the saved Session Reroute Handoff Pak of a session, or the ``latest``."""
    target = target.strip()
    if not target:
        return None
    try:
        from tokenpak.proxy._handoff_check import read_saved_handoffs
        from tokenpak.proxy.reroute import load_reroute_config

        hdir = load_reroute_config().resolved_handoff_dir()
    except Exception:
        return None
    item = next(read_saved_handoffs(hdir, "" if target == "latest" else target), None)
    if item is None:
        return None
    if "omitted" in item:
        when = f" ({item['created_at']})" if item.get("created_at") else ""
        return f"{_NOT_SHOWN}{item['omitted']}{when}. Its file: {item['path']}"
    return str(item["seed_prompt"]).strip()


def _load_transferred_seed(target: str) -> Optional[tuple[str, str]]:
    """``Pak`` and the seed of a confirmed transfer, or ``Error`` and why there is none.

    ``None`` if *target* is no hold ID.
    """
    if not re.fullmatch(r"tpg_[0-9a-f]{16}", target):
        return None
    try:
        from tokenpak.proxy._handoff_transfer import hold_store_path, retrieve_committed_transfer

        store = hold_store_path()
        if _os.path.exists(store):
            found = retrieve_committed_transfer(target, audit_db_path=store)
            if found is not None:
                return "Pak", found.seed_prompt
    except Exception:
        pass
    detail = (
        "No confirmed transfer has this ID. The user confirms one with: tokenpak reroute transfer"
    )
    return "Error", json.dumps({"error": "transfer_not_found", "detail": detail})


def _mcp_caller_source_tool() -> str:
    """Resolve the MCP client's own tool/harness provenance from its launch env.

    Only returns values matching the proxy's strict single-line identifier format
    so unexpected env strings never cause ``journal_write`` HTTP 400 errors.
    """
    import re as _re

    ident_re = _re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    for var in ("TOKENPAK_HARNESS", "TOKENPAK_CLIENT", "TOKENPAK_TOOL"):
        raw = _os.environ.get(var) or ""
        if raw and ident_re.fullmatch(raw) and _can_name_a_client(raw):
            return raw
    return ""


def _can_name_a_client(name: str) -> bool:
    """Whether the proxy stores a note with this name. It refuses one with a key."""
    if len(name) < 16 and not any(letter.isdigit() for letter in name):
        return True  # It can hold no key, and the check takes a second to load.
    from tokenpak.proxy.app_endpoints import _label_can_be_stored

    return _label_can_be_stored(name)


def _verified_mailbox_list() -> list[dict[str, Any]]:
    """List verified, non-expired, non-revoked v2 handoffs for the bound receiver (read-only)."""
    from tokenpak import _paths
    from tokenpak.context.bridge import HandoffMailbox, resolve_receiver_binding

    try:
        binding = resolve_receiver_binding()
        if binding is None:
            return []
        # Read-only listing: pass bridge=None so listing NEVER creates ctx_store.db.
        mailbox = HandoffMailbox(binding.mailbox_dir, None)
        return mailbox.list_for_receiver(binding, extra_pak_dirs=(_paths.under("paks"),))
    except Exception:
        return []


def _try_claim_verified_handoff(state: CompanionState, target: str) -> Optional[tuple[bool, str]]:
    """Attempt exact-ID verified claim-on-load when a receiver handoff binding is active.

    Returns ``None`` when no receiver handoff binding is configured or *target*
    is not a signed v2 handoff (or reserved alias/prefix when verified handoffs
    exist for this receiver), preserving full backward compatibility with v1
    capsules and aliases when no verified v2 handoffs are present.
    Returns ``(True, json_payload)`` on verified claim, or ``(False, error_json)``
    on fail-closed verification error.
    """
    from tokenpak import _paths
    from tokenpak.context.bridge import (
        _EXACT_MANIFEST_ID_RE,
        _RESERVED_AMBIGUOUS_IDS,
        ContextBridge,
        HandoffMailbox,
        resolve_receiver_binding,
    )
    from tokenpak.context.store import ContextStore
    from tokenpak.protocol.handoff_v2 import HandoffVerificationError
    from tokenpak.status.binding import valid_session

    binding = resolve_receiver_binding()
    if binding is None:
        return None

    clean_target = (target or "").strip()
    extra_dirs = (_paths.under("paks"),)
    ro_mailbox = HandoffMailbox(binding.mailbox_dir, None)
    verified_for_receiver = ro_mailbox.list_for_receiver(binding, extra_pak_dirs=extra_dirs)
    verified_ids = [str(item["manifest_id"]) for item in verified_for_receiver]

    # Refuse reserved aliases ("latest", "active", "current") ONLY when verified
    # v2 handoffs exist for THIS receiver, preserving legacy v1 capsule aliases
    # when no verified v2 handoffs are present.
    if clean_target.lower() in _RESERVED_AMBIGUOUS_IDS:
        if not verified_ids:
            return None
        return (
            False,
            json.dumps(
                {
                    "error": "handoff_verification_failed",
                    "code": "exact_id_required",
                    "detail": (
                        f"Ambiguous alias {clean_target!r} is refused while verified "
                        "handoffs exist for this receiver; pass the exact manifest_id."
                    ),
                }
            ),
        )

    # Non-v2 session IDs (e.g. "sess@host", "my session") cannot match a signed v2
    # manifest ID; fall through to v1 capsule lookup cleanly.
    if not _EXACT_MANIFEST_ID_RE.fullmatch(clean_target):
        return None

    try:
        found = ro_mailbox.discover_exact_id(clean_target, extra_pak_dirs=extra_dirs)
    except HandoffVerificationError as exc:
        return (
            False,
            json.dumps(
                {
                    "error": "handoff_verification_failed",
                    "code": exc.code,
                    "detail": exc.detail,
                }
            ),
        )

    if found is None:
        # Check prefix/substring refusal ONLY against THIS receiver's own verified
        # handoff manifest IDs (never leaking other recipients' mailbox entries or
        # blocking unrelated legacy v1 capsule IDs).
        if clean_target and any(
            vid != clean_target and (clean_target in vid or vid.startswith(clean_target))
            for vid in verified_ids
        ):
            return (
                False,
                json.dumps(
                    {
                        "error": "handoff_verification_failed",
                        "code": "exact_id_required",
                        "detail": (
                            f"Partial or substring handoff ID {clean_target!r} is "
                            "forbidden; pass the exact manifest_id."
                        ),
                    }
                ),
            )
        return None

    if not valid_session(state.session_id):
        return (
            False,
            json.dumps(
                {
                    "error": "session_unavailable",
                    "detail": "a bound receiver session identity is required to claim a handoff",
                }
            ),
        )

    store = ContextStore(binding.ctx_store_path)
    mailbox = HandoffMailbox(binding.mailbox_dir, ContextBridge(store))
    try:
        claimed = mailbox.claim_exact_id(
            clean_target,
            binding=binding,
            claim_session_id=state.session_id,
            extra_pak_dirs=extra_dirs,
        )
    except HandoffVerificationError as exc:
        return (
            False,
            json.dumps(
                {
                    "error": "handoff_verification_failed",
                    "code": exc.code,
                    "detail": exc.detail,
                }
            ),
        )

    return (
        True,
        json.dumps(
            {
                "verified": True,
                "profile": claimed.manifest.profile,
                "manifest_id": claimed.manifest.manifest_id,
                "issuer": claimed.manifest.issuer,
                "recipient": claimed.manifest.recipient,
                "scope_project": claimed.manifest.scope_project,
                "workspace": claimed.manifest.workspace,
                "source_session": claimed.manifest.source_session,
                "revision": claimed.manifest.revision,
                "claim_session_id": claimed.claim_session_id,
                "continuation_pak": dict(claimed.manifest.continuation_pak),
                "claimed_artifacts": list(claimed.artifact_uris),
            },
            indent=2,
        ),
    )


def _handle_load_capsule(state: CompanionState, args: dict[str, Any]) -> str:
    """Load / list memory capsules and TPK Session Reroute Handoff Paks."""
    session_id = str(args.get("session_id", "")).strip()
    raw_session_ids = args.get("session_ids")
    raw_include_journal = args.get("include_journal", False)
    if not isinstance(raw_include_journal, bool):
        return json.dumps({"error": "include_journal must be a boolean"})
    include_journal = raw_include_journal

    # Preserve the legacy single-session and list responses byte-for-byte when
    # no saved reroute handoff Paks are present.
    if raw_session_ids is None and not include_journal:
        if not session_id:
            verified = _verified_mailbox_list()
            status, body = _proxy_get("/tpk/v1/capsules", {"limit": 10})
            if status == 0:
                if verified:
                    return json.dumps({"verified_handoffs": verified}, indent=2)
                return json.dumps(_proxy_transport_error(body))
            if status >= 400:
                if verified:
                    return json.dumps({"verified_handoffs": verified}, indent=2)
                return json.dumps(body)
            handoffs, older = _list_local_reroute_handoffs(limit=10)
            if (handoffs or older or verified) and isinstance(body, dict):
                body = dict(body)
                if older:
                    body["older_handoff_files"] = older
                if handoffs:
                    body["handoff_paks"] = handoffs
                if verified:
                    body["verified_handoffs"] = verified
            return json.dumps(body, indent=2)

        if (seed := _load_transferred_seed(session_id)) is not None:
            return seed[1]

        # Signed v2 exact-ID verify + claim-on-load runs BEFORE proxy/seed_prompt
        # fallback so trusted handoffs never silently downgrade to unverified text.
        claimed_res = _try_claim_verified_handoff(state, session_id)
        if claimed_res is not None:
            return claimed_res[1]

        # Carry the CALLER's session_id so the proxy can attribute the
        # load_capsule savings event to the right session journal.
        params = {}
        if state.session_id:
            params["caller_session_id"] = state.session_id
        status, body = _proxy_get(
            f"/tpk/v1/capsules/{_url_parse.quote(session_id, safe='')}",
            params,
        )
        if status == 0:
            handoff = _load_local_reroute_handoff(session_id)
            if handoff is not None:
                return handoff
            return json.dumps(_proxy_transport_error(body))
        if status >= 400:
            handoff = _load_local_reroute_handoff(session_id)
            if handoff is not None:
                return handoff
            return json.dumps(body)
        # Preserve the old behavior of returning the capsule CONTENT as a bare
        # string when a specific session was requested.
        if isinstance(body, dict) and "content" in body:
            return body["content"]
        return json.dumps(body)

    if raw_session_ids is not None and not isinstance(raw_session_ids, list):
        return json.dumps({"error": "session_ids must be an array of strings"})
    if raw_session_ids is not None and not all(
        isinstance(value, str) and value.strip() for value in raw_session_ids
    ):
        return json.dumps({"error": "session_ids must contain non-empty strings"})
    if raw_session_ids is not None and len(raw_session_ids) > 10:
        return json.dumps({"error": "session_ids supports at most 10 sessions"})

    requested_ids = [session_id] if session_id else []
    for value in raw_session_ids or []:
        candidate = value.strip()
        if candidate and candidate not in requested_ids:
            requested_ids.append(candidate)
    if not requested_ids:
        return json.dumps({"error": "provide session_id or session_ids for batched retrieval"})
    if len(requested_ids) > 10:
        return json.dumps({"error": "session_ids supports at most 10 sessions"})

    sections: list[str] = []
    free = _MAX_BATCH_BYTES
    # The ID can be the reason why there is only a record.
    shown = {
        target: f"session {number} of this call"
        for number, target in enumerate(requested_ids, 1)
        if (_load_local_reroute_handoff(target) or "").startswith(_NOT_SHOWN)
    }

    def as_text(target: str, body: Any) -> str:
        """The answer of the proxy, without the ID in the fields that repeat it."""
        if target in shown and isinstance(body, dict):
            own = {
                name: shown[target] for name in ("session_id", "detail") if body.get(name) == target
            }
            body = {**body, **own}
        return json.dumps(body, ensure_ascii=False, separators=(",", ":"))

    def add(kind: str, target: str, text: str, tool: str) -> None:
        nonlocal free
        target = shown.get(target, target)
        section = f"[{kind}: {target}]\n{text}"
        size = len(section.encode("utf-8", "replace"))
        if size > free:
            detail = f"{size} bytes. Ask for it alone: {tool} with session_id."
            error = {"error": "batch_too_long", "detail": detail}
            section = f"[{kind}: {target}]\n{json.dumps(error)}"
            size = len(section)
        sections.append(section)
        free -= size

    if include_journal:
        for target in requested_ids:
            status, body = _proxy_get(
                f"/tpk/v1/journal/{_url_parse.quote(target, safe='')}",
                {"limit": 20},
            )
            if status == 0:
                body = _proxy_transport_error(body)
            add("Journal", target, as_text(target, body), "journal_read")

    caller_params = {"caller_session_id": state.session_id} if state.session_id else {}
    for target in requested_ids:
        if (seed := _load_transferred_seed(target)) is not None:
            add(seed[0], target, seed[1], "load_pak")
            continue
        claimed_res = _try_claim_verified_handoff(state, target)
        if claimed_res is not None:
            add("Pak", target, claimed_res[1], "load_pak")
            continue
        status, body = _proxy_get(
            f"/tpk/v1/capsules/{_url_parse.quote(target, safe='')}",
            caller_params,
        )
        if status == 0:
            handoff = _load_local_reroute_handoff(target)
            if handoff is not None:
                add("Pak", target, handoff, "load_pak")
                continue
            body = _proxy_transport_error(body)
        if status < 400 and isinstance(body, dict) and "content" in body:
            content = str(body["content"])
        else:
            handoff = _load_local_reroute_handoff(target)
            if handoff is not None:
                content = handoff
            else:
                content = as_text(target, body)
        add("Pak", target, content, "load_pak")
    return "\n\n".join(sections)


def _handle_prune_context(state: CompanionState, args: dict[str, Any]) -> str:
    """Compress verbose content via proxy /tpk/v1/compress."""
    text = args.get("text", "")
    if not text:
        return json.dumps({"error": "No text provided"})
    body = {
        "text": text,
        "max_tokens": args.get("max_tokens", 2000),
    }
    if state.session_id:
        body["session_id"] = state.session_id  # proxy records savings to journal
    status, resp = _proxy_post("/tpk/v1/compress", body)
    if status == 0:
        return json.dumps(_proxy_transport_error(resp))
    if status >= 400:
        return json.dumps(resp)
    # Wrap actual reductions in the Pak envelope so compressed content that
    # re-enters model context is attributable to TokenPak.
    if isinstance(resp, dict) and resp.get("pruned_text") and resp.get("reduction_pct", 0) > 0:
        from ..capsules.builder import _wrap_capsule

        resp = dict(resp)
        resp["pruned_text"] = _wrap_capsule(text, resp["pruned_text"])
    return json.dumps(resp)


def _handle_journal_read(state: CompanionState, args: dict[str, Any]) -> str:
    """Read journal entries via proxy /tpk/v1/journal/*."""
    target = args.get("session_id") or state.session_id
    entry_type = args.get("entry_type")
    limit = args.get("limit", 20)

    if not target:
        # List recent sessions
        status, body = _proxy_get("/tpk/v1/journal/sessions", {"limit": 10})
    else:
        params: dict[str, Any] = {"limit": limit}
        if entry_type:
            params["entry_type"] = entry_type
        status, body = _proxy_get(
            f"/tpk/v1/journal/{_url_parse.quote(target, safe='')}",
            params,
        )

    if status == 0:
        return json.dumps(_proxy_transport_error(body))
    if status >= 400:
        return json.dumps(body)
    return json.dumps(body, indent=2)


def _handle_journal_write(state: CompanionState, args: dict[str, Any]) -> str:
    """Add a semantic note to the current session journal via proxy POST."""
    content = args.get("content", "")
    if not isinstance(content, str) or not content.strip():
        return json.dumps({"error": "No content provided"})

    entry_type = args.get("entry_type", "user")
    if not isinstance(entry_type, str) or entry_type not in {"user", "milestone", "handoff"}:
        return json.dumps({"error": "entry_type must be user, milestone, or handoff"})

    raw_references = args.get("references", [])
    if not isinstance(raw_references, list) or not all(
        isinstance(reference, str) and reference.strip() for reference in raw_references
    ):
        return json.dumps({"error": "references must be an array of non-empty strings"})
    if len(raw_references) > 20:
        return json.dumps({"error": "references supports at most 20 items"})

    session_id = state.session_id
    if not session_id:
        return json.dumps({"error": "No active session"})

    body: dict[str, Any] = {"content": content, "entry_type": entry_type}
    caller_tool = _mcp_caller_source_tool()
    if caller_tool:
        body["source_tool"] = caller_tool
    if raw_references:
        body["metadata"] = {
            "references": [reference.strip() for reference in raw_references],
        }
    status, body = _proxy_post(
        f"/tpk/v1/journal/{_url_parse.quote(session_id, safe='')}/entry",
        body,
    )
    if status == 0:
        return json.dumps(_proxy_transport_error(body))
    if status >= 400:
        return json.dumps(body)
    return json.dumps(body)


def _handle_session_info(state: CompanionState, args: dict[str, Any]) -> str:
    """Environment snapshot: merges local companion state with proxy status.

    Companion-local fields (session_id, call_count, config) stay in-process
    since they describe the companion's own process. Proxy-owned state
    (version, uptime, mode, cache_ttl, vault, session counters) comes from
    /tpk/v1/session/info. Proxy-down returns the local-only view with a
    "proxy" block indicating the degradation.
    """
    local = {
        "companion_version": "0.1.0",
        "session_id": state.session_id,
        "call_count": state.call_count,
        "config": {
            "profile": state.config.profile,
            "budget_daily_usd": state.config.budget_daily_usd,
            "hooks_enabled": state.config.hooks_enabled,
            "prune_threshold": state.config.prune_threshold,
            "memory_dirs": [str(p) for p in getattr(state.config, "memory_dirs", [])],
        },
    }
    # Make "no lessons" self-explaining: report whether a memory source is
    # configured at all (TOKENPAK_COMPANION_MEMORY_DIRS / vault), so a
    # fresh user knows why ingestion may be empty and how to point it at notes.
    if not local["config"]["memory_dirs"]:
        local["config"]["memory_source_hint"] = (
            "no memory dirs configured — set TOKENPAK_COMPANION_MEMORY_DIRS to "
            "directories of your own Markdown notes, then ingest them with the "
            "companion memory-source API (ingest_from_dir / ingest_sources)"
        )
    status, proxy_info = _proxy_get("/tpk/v1/session/info")
    if status == 200:
        local["proxy"] = proxy_info
    elif status == 0:
        local["proxy"] = _proxy_transport_error(proxy_info)
    else:
        local["proxy"] = proxy_info
    return json.dumps(local, indent=2)


# ---------------------------------------------------------------------------
# Proxy REST client — thin HTTP wrapper used by vault_* (and future) tools.
# Per 2026-04-17 architecture: proxy owns the state, companion calls it.
# ---------------------------------------------------------------------------

import http.client as _http_client
import math as _math
import os as _os
import socket as _socket
import urllib.error as _url_err
import urllib.parse as _url_parse
import urllib.request as _url_req

_DEFAULT_PROXY_TIMEOUT_S = 5.0
_DEFAULT_CACHE_AUDIT_TIMEOUT_S = 20.0
_MAX_CACHE_AUDIT_TIMEOUT_S = 300.0
_CACHE_AUDIT_TIMEOUT_ENV = "TOKENPAK_CACHE_AUDIT_TIMEOUT_SECONDS"


# The longest answer of the proxy that a tool takes. A tool result is for the
# context of a model, so a longer one has no use and only fills the memory.
_MAX_PROXY_ANSWER_BYTES = 8 * 1024 * 1024
# All parts of one `load_pak` answer together, about 64,000 tokens.
_MAX_BATCH_BYTES = 256 * 1024
#: One part of a shared object, as in ``ContextStore.resolve_range``.
_MAX_CTX_PART_BYTES = 16 * 1024


def _proxy_base_url() -> str:
    from tokenpak._proxy_url import proxy_base_url

    return proxy_base_url()


def _cache_audit_timeout() -> float:
    raw = (_os.environ.get(_CACHE_AUDIT_TIMEOUT_ENV) or "").strip()
    if not raw:
        return _DEFAULT_CACHE_AUDIT_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError:
        return _DEFAULT_CACHE_AUDIT_TIMEOUT_S
    if not _math.isfinite(value) or value <= 0.0:
        return _DEFAULT_CACHE_AUDIT_TIMEOUT_S
    return min(value, _MAX_CACHE_AUDIT_TIMEOUT_S)


def _is_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, _socket.timeout)):
        return True
    if isinstance(exc, _url_err.URLError):
        return isinstance(exc.reason, (TimeoutError, _socket.timeout))
    return False


def _proxy_transport_error(
    body: dict[str, Any],
    *,
    default_detail: str = "",
) -> dict[str, Any]:
    error_code = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error_code, str) or not error_code:
        error_code = "proxy_unreachable"
    raw_detail = body.get("detail") if isinstance(body, dict) else None
    detail = raw_detail if isinstance(raw_detail, str) and raw_detail else default_detail
    return {"error": error_code, "detail": detail}


def _read_answer(response: Any) -> Any:
    """The JSON of an answer. Raises ValueError when it is too long or not JSON."""
    raw = response.read(_MAX_PROXY_ANSWER_BYTES + 1)
    if len(raw) > _MAX_PROXY_ANSWER_BYTES:
        raise _AnswerTooLongError(
            f"the answer is longer than {_MAX_PROXY_ANSWER_BYTES} bytes, ask for less"
        )
    missing = getattr(response, "length", None)
    if isinstance(missing, int) and missing > 0:  # `read` with a limit tells nothing of a cut.
        raise _http_client.IncompleteRead(raw, missing)
    return json.loads(raw.decode("utf-8"))


class _AnswerTooLongError(ValueError):
    pass


def _proxy_request(
    method: str,
    path: str,
    params: Optional[dict[str, Any]] = None,
    body: Optional[dict[str, Any]] = None,
    *,
    timeout: float = _DEFAULT_PROXY_TIMEOUT_S,
) -> tuple[int, dict[str, Any]]:
    """HTTP call against the local proxy's /tpk/v1/* app API.

    Returns (status_code, json_body). Never raises — network/parse errors
    become (0, {"error": ..., "detail": ...}) so tool handlers can
    degrade gracefully.
    """
    url = _proxy_base_url().rstrip("/") + path
    if params:
        url = f"{url}?{_url_parse.urlencode({k: v for k, v in params.items() if v is not None})}"
    data: Optional[bytes] = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
    req = _url_req.Request(url, method=method, data=data)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    key = _os.environ.get("TOKENPAK_PROXY_KEY", "").strip()
    if key:
        req.add_header("X-TPK-Key", key)
    try:
        with _url_req.urlopen(req, timeout=timeout) as resp:
            try:
                return resp.status, _read_answer(resp)
            except _AnswerTooLongError as exc:
                return 0, {"error": "answer_too_long", "detail": str(exc)}
            except (ValueError, RecursionError) as exc:
                return resp.status, {"error": "invalid_json", "detail": str(exc)}
    except _url_err.HTTPError as exc:
        try:
            parsed = _read_answer(exc)
        except Exception:
            parsed = {"error": f"http_{exc.code}", "detail": str(exc)}
        return exc.code, parsed
    except Exception as exc:
        if _is_timeout_error(exc):
            return 0, {
                "error": "proxy_timeout",
                "detail": f"request to {path} timed out after {timeout:g}s",
            }
        return 0, {"error": "proxy_unreachable", "detail": str(exc)}


def _proxy_get(
    path: str,
    params: Optional[dict[str, Any]] = None,
    *,
    timeout: float = _DEFAULT_PROXY_TIMEOUT_S,
) -> tuple[int, dict[str, Any]]:
    return _proxy_request("GET", path, params=params, timeout=timeout)


def _proxy_post(
    path: str,
    body: Optional[dict[str, Any]] = None,
    params: Optional[dict[str, Any]] = None,
    *,
    timeout: float = _DEFAULT_PROXY_TIMEOUT_S,
) -> tuple[int, dict[str, Any]]:
    return _proxy_request("POST", path, params=params, body=body, timeout=timeout)


# ---------------------------------------------------------------------------
# Vault access — exposes V1/V4/V6/V8 Free features as MCP tools.
# Thin HTTP wrappers over the proxy's /tpk/v1/vault/* endpoints so the
# companion does NOT hold its own VaultIndex instance.
# ---------------------------------------------------------------------------


def _handle_vault_search(state: CompanionState, args: dict[str, Any]) -> str:
    """Search the vault via the proxy's /tpk/v1/vault/search endpoint."""
    query = str(args.get("query", "")).strip()
    if not query:
        return json.dumps({"error": "query is required"})
    try:
        limit = int(args.get("limit", 5))
    except (TypeError, ValueError):
        limit = 5
    limit = max(1, min(20, limit))

    status, body = _proxy_get("/tpk/v1/vault/search", {"q": query, "limit": limit})
    if status == 0:
        return json.dumps(
            _proxy_transport_error(
                body, default_detail="is the tokenpak proxy running? try `tokenpak start`"
            )
        )
    if status >= 400:
        return json.dumps(body)
    # Pass through the proxy's response shape as-is; it already matches our contract.
    return json.dumps(body, indent=2)


def _handle_vault_retrieve(state: CompanionState, args: dict[str, Any]) -> str:
    """Fetch a vault block via the proxy's /tpk/v1/vault/block/{id} endpoint."""
    block_id = str(args.get("block_id", "")).strip()
    path_hint = str(args.get("path", "")).strip()
    if not block_id and not path_hint:
        return json.dumps({"error": "provide block_id or path"})

    # If only a path hint is given, resolve via search first to get an exact id.
    if not block_id and path_hint:
        status, body = _proxy_get("/tpk/v1/vault/search", {"q": path_hint, "limit": 20})
        if status == 0:
            return json.dumps(_proxy_transport_error(body))
        if status >= 400:
            return json.dumps(body)
        # The search looks into the text, so a result can be another file.
        paths = {
            str(row.get("block_id")): str(row.get("path")) for row in body.get("results") or []
        }
        part = path_hint.replace("\\", "/").lower()
        found = [key for key, path in paths.items() if part in path.replace("\\", "/").lower()]
        if not found:
            error = {"error": "block_not_found", "path": path_hint}
            return json.dumps({**error, "similar": list(paths.values())[:5]})
        block_id = min(found, key=lambda key: len(paths[key]))

    status, body = _proxy_get(f"/tpk/v1/vault/block/{_url_parse.quote(block_id, safe='')}")
    if status == 0:
        return json.dumps(_proxy_transport_error(body))
    if status >= 400:
        return json.dumps(body)
    return json.dumps(body, indent=2)


# ---------------------------------------------------------------------------
# TPK Control-Plane MCP tools (check_reroute, cache_audit, resolve_ctx)
# Registered with core=False so lean-profile schema overhead stays zero.
# ---------------------------------------------------------------------------


def _handle_check_reroute(state: CompanionState, args: dict[str, Any]) -> str:
    """Evaluate continue-vs-cold-start economics via proxy POST /v1/messages/reroute."""
    session_id = str(
        args.get("session_id") or state.session_id or current_session_id() or ""
    ).strip()
    model = str(args.get("model") or "claude-sonnet-4-6").strip()
    messages = args.get("messages")
    prompt = args.get("prompt")
    if messages is None:
        if isinstance(prompt, str) and prompt.strip():
            messages = [{"role": "user", "content": prompt.strip()}]
        else:
            messages = [{"role": "user", "content": "Evaluate current session continuation."}]
    elif not isinstance(messages, list):
        return json.dumps({"error": "messages must be a list of {role, content} objects"})

    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "emit_handoff_pak": bool(args.get("emit_handoff_pak", True)),
    }
    if session_id:
        body["session_id"] = session_id
    if args.get("system") is not None:
        body["system"] = args["system"]
    if args.get("horizon_turns") is not None:
        try:
            body["horizon_turns"] = max(1, int(args["horizon_turns"]))
        except (TypeError, ValueError):
            return json.dumps({"error": "horizon_turns must be an integer"})
    if args.get("cache_warmth"):
        body["cache_warmth"] = str(args["cache_warmth"])

    status, resp = _proxy_post("/v1/messages/reroute", body)
    if status == 0:
        return json.dumps(_proxy_transport_error(resp))
    if status >= 400:
        return json.dumps(resp)
    return json.dumps(resp, indent=2)


def _handle_cache_audit(state: CompanionState, args: dict[str, Any]) -> str:
    """Query prompt-cache hit rate & invalidation forensics via proxy GET /v1/cache-audit."""
    params: dict[str, Any] = {}
    hours = args.get("hours", 24)
    if hours is not None:
        params["hours"] = hours
    model = str(args.get("model") or "").strip()
    if model:
        params["model"] = model
    session_id = str(args.get("session_id") or "").strip()
    if session_id:
        params["session_id"] = session_id

    status, resp = _proxy_get("/v1/cache-audit", params, timeout=_cache_audit_timeout())
    if status == 0:
        return json.dumps(_proxy_transport_error(resp))
    if status >= 400:
        return json.dumps(resp)
    return json.dumps(resp, indent=2)


def _handle_resolve_ctx(state: CompanionState, args: dict[str, Any]) -> str:
    """Tier-1 selective pull for a content-addressed ``ctx://`` artifact from ContextStore.

    The store and the recipient are not tool arguments: the store comes from
    the operator (``TOKENPAK_CTX_STORE`` or ``<TokenPak home>/ctx_store.db``)
    and the recipient is the bound session. A call that passes ``store_path``
    or ``recipient`` is refused before any store is opened, and a call without
    a valid bound session fails closed. Post-claim artifact revocation is
    enforced via ``ContextStore`` (``ContextBridge.revoke_handoff()``), while
    receiver trust-file revocation blocks future discovery and claims.

    With ``offset`` or ``length``, the answer is a part of the object, and
    ``next_offset`` says where the next part starts.
    """
    from tokenpak.status.binding import valid_session

    if "store_path" in args:
        return json.dumps(
            {"error": "invalid_store_path", "detail": "storage is configured by the operator"}
        )
    if "recipient" in args:
        return json.dumps(
            {
                "error": "invalid_recipient",
                "detail": "the recipient is the bound session and cannot be passed",
            }
        )

    raw_ref = str(args.get("sha256") or args.get("uri") or "").strip()
    if raw_ref.startswith("ctx://"):
        raw_ref = raw_ref[len("ctx://") :]
    digest = raw_ref.strip().lower()
    if not digest or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        return json.dumps(
            {"error": "invalid_sha256", "detail": "provide a 64-hex sha256 or ctx://<sha256>"}
        )

    recipient = state.session_id
    if not valid_session(recipient):
        return json.dumps(
            {"error": "session_unavailable", "detail": "a bound session identity is required"}
        )
    try:
        max_bytes = max(1, min(262_144, int(args.get("max_bytes", 16_384))))
    except (TypeError, ValueError, OverflowError):
        max_bytes = 16_384
    # Some clients send null for an argument that is not given.
    part = {key: args[key] for key in ("offset", "length") if args.get(key) is not None}
    offset, length = part.get("offset", 0), part.get("length", _MAX_CTX_PART_BYTES)
    if type(offset) is not int or not 0 <= offset < 2**63:
        return json.dumps(
            {"error": "invalid_range", "detail": "offset must be a whole number from 0"}
        )
    if type(length) is not int or not 1 <= length <= _MAX_CTX_PART_BYTES:
        detail = f"length must be a whole number from 1 to {_MAX_CTX_PART_BYTES}"
        return json.dumps({"error": "invalid_range", "detail": detail})

    store_arg = str(_os.environ.get("TOKENPAK_CTX_STORE") or "").strip()
    if store_arg:
        db_path = Path(store_arg)
    else:
        from tokenpak import _paths

        db_path = _paths.under("ctx_store.db")
        # An older version can have left the store in the other home. But if the operator
        # chose a home, no other one is opened.
        chosen = str(_os.environ.get(_paths.ENV_VAR) or "").strip()
        if not chosen and not db_path.is_file():
            db_path = _paths.resolve_existing("ctx_store.db") or db_path

    import sqlite3

    from tokenpak.context.codec import HandoffCodecError
    from tokenpak.context.store import ContextStore

    # A lookup never creates a store: a missing store holds no artifacts, so
    # it gets the same uniform refusal as a digest the store does not hold.
    try:
        if not db_path.is_file():
            raise HandoffCodecError("not_resolvable", "artifact unavailable or unauthorized")
        store = ContextStore(db_path)
        if not part:
            blob = store.resolve_chunk(digest, recipient=recipient, max_bytes=max_bytes)
            return json.dumps(
                {"sha256": digest, "bytes": len(blob), **_ctx_content(blob)}, indent=2
            )
        blob, total = store.resolve_range(
            digest, recipient=recipient, offset=offset, length=min(length, max_bytes)
        )
    except HandoffCodecError as exc:
        return json.dumps({"error": exc.code, "detail": str(exc)})
    except (OSError, sqlite3.Error) as exc:
        return json.dumps({"error": "store_unavailable", "detail": type(exc).__name__})

    blob = _whole_characters(blob)
    end = offset + len(blob)
    return json.dumps(
        {
            "sha256": digest,
            "offset": offset,
            "bytes": len(blob),
            "total_bytes": total,
            "next_offset": end if end < total else None,
            "eof": end >= total,
            **_ctx_content(blob),
        },
        indent=2,
    )


def _ctx_content(blob: bytes) -> dict[str, str]:
    """*blob* as text if it is UTF-8, else as base64. Both give the exact bytes back."""
    import base64

    try:
        return {"encoding": "utf-8", "content": blob.decode("utf-8")}
    except UnicodeDecodeError:
        return {"encoding": "base64", "content": base64.b64encode(blob).decode("ascii")}


def _whole_characters(blob: bytes) -> bytes:
    """*blob* without a character that its end cuts. The next part starts with this one.

    Other bytes stay as they are, also a part that is shorter than its first character:
    each part must have at least one byte.
    """
    try:
        blob.decode("utf-8")
    except UnicodeDecodeError as error:
        if error.start and error.reason == "unexpected end of data":
            return blob[: error.start]
    return blob


# ---------------------------------------------------------------------------
# Tool registry — add new tools here
# ---------------------------------------------------------------------------

TOOLS: list[ToolDef] = [
    ToolDef(
        name="estimate_tokens",
        description="Estimate token count for text or a file. Cost tracking is automatic via hooks — reserve this for a go/no-go decision on very large content, not routine bookkeeping.",
        input_schema={
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Text to estimate tokens for"},
                "file_path": {
                    "type": "string",
                    "description": "Path to a file (alternative to text)",
                },
            },
        },
        handler=_handle_estimate_tokens,
        core=False,
    ),
    ToolDef(
        name="session_economics",
        description="Read the deterministic session trip-computer: spent tokens/cost, burn, binding runway, guard state, and forecast availability. Read-only; facts and explicit unknowns only — no recommendations.",
        input_schema={
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Session to read (omit for the active/most recent session)",
                },
            },
        },
        handler=_handle_session_economics,
        core=False,
    ),
    ToolDef(
        name="check_budget",
        description="Report the remaining TokenPak cost budget for this session and today. The pre-send hook enforces the budget automatically — call this only when the user asks about budget.",
        input_schema={"type": "object", "properties": {}},
        handler=_handle_check_budget,
        core=False,
    ),
    ToolDef(
        name="load_pak",
        description=(
            "Load prior work from one or more Paks. Pass session_ids and include_journal to "
            "retrieve what you need together; omit IDs to list available Paks. For a signed "
            "handoff, 'verified' covers the signed manifest, its scope and the authorization, "
            "not the bytes behind 'claimed_artifacts': resolve_ctx checks those when it reads them."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Session ID to load (omit to list available)",
                },
                "session_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 10,
                    "description": "Session IDs to load together",
                },
                "include_journal": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include each requested session's journal digest",
                },
            },
        },
        handler=_handle_load_capsule,
    ),
    ToolDef(
        name="load_capsule",
        description="Deprecated legacy alias of load_pak (capsule is the pre-rebrand name for a Pak). Prefer load_pak.",
        input_schema={
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Session ID to load (omit to list available)",
                },
                "session_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 10,
                    "description": "Session IDs to load together",
                },
                "include_journal": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include each requested session's journal digest",
                },
            },
        },
        handler=_handle_load_capsule,
        core=False,
    ),
    ToolDef(
        name="prune_context",
        description="Compress verbose text (large tool outputs, error logs) with TokenPak to reduce token usage. Keeps the beginning and end, elides the middle.",
        input_schema={
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Text to prune"},
                "max_tokens": {
                    "type": "integer",
                    "description": "Target token count (default 2000)",
                    "default": 2000,
                },
            },
            "required": ["text"],
        },
        handler=_handle_prune_context,
    ),
    ToolDef(
        name="journal_read",
        description="Read the named session journal. An omitted or empty session_id reads the current session, or lists recent sessions when no session is bound.",
        input_schema={
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Session to query. Defaults to the current session, or recent sessions if unbound.",
                },
                "entry_type": {
                    "type": "string",
                    "description": "Filter by type: auto, user, milestone, handoff, cost",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max entries to return (default 20)",
                    "default": 20,
                },
            },
        },
        handler=_handle_journal_read,
    ),
    ToolDef(
        name="journal_write",
        description="Add one durable semantic record to the TokenPak session journal. Use milestone for decisions, changed constraints, verified outcomes, or blockers; use handoff at a recovery boundary. Routine activity needs no entry.",
        input_schema={
            "type": "object",
            "properties": {
                "content": {"type": "string", "description": "The journal note to save"},
                "entry_type": {
                    "type": "string",
                    "enum": ["user", "milestone", "handoff"],
                    "default": "user",
                    "description": "Semantic record type",
                },
                "references": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "maxItems": 20,
                    "description": "Source or evidence references needed to recover the record",
                },
            },
            "required": ["content"],
        },
        handler=_handle_journal_write,
    ),
    ToolDef(
        name="session_info",
        description="Get TokenPak companion status, session stats, and configuration.",
        input_schema={"type": "object", "properties": {}},
        handler=_handle_session_info,
        core=False,
    ),
    ToolDef(
        name="vault_search",
        description=(
            "Search the indexed vault by BM25; returns top-K matching blocks "
            "with relevance scores. Use when the user references docs, code, "
            "or knowledge stored in the local vault."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query (words or phrase)"},
                "limit": {
                    "type": "integer",
                    "description": "Max results (default 5, max 20)",
                    "default": 5,
                },
            },
            "required": ["query"],
        },
        handler=_handle_vault_search,
    ),
    ToolDef(
        name="vault_retrieve",
        description=(
            "Fetch the full content of a specific vault block by block_id "
            "(exact match, from vault_search results) or by path substring "
            "(shortest path that matches). Returns content + metadata."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "block_id": {"type": "string", "description": "Exact block_id from vault_search"},
                "path": {
                    "type": "string",
                    "description": "Path substring to match (alternative to block_id)",
                },
            },
        },
        handler=_handle_vault_retrieve,
    ),
    ToolDef(
        name="check_reroute",
        description=(
            "Evaluate whether continuing this session or cold-starting with a compact Handoff Pak "
            "is cheaper over the next turns (cache warmth, TTL cliff, and topic drift)."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Session ID to evaluate (default: current session)",
                },
                "model": {
                    "type": "string",
                    "description": "Model ID for pricing math (default: claude-sonnet-4-6)",
                },
                "prompt": {
                    "type": "string",
                    "description": "Next user turn text to test for topic drift and cost",
                },
                "messages": {
                    "type": "array",
                    "description": "Optional full messages array (overrides prompt)",
                },
                "horizon_turns": {
                    "type": "integer",
                    "description": "Remaining turns to amortize cold-start over",
                },
                "emit_handoff_pak": {
                    "type": "boolean",
                    "default": True,
                    "description": "Write a Handoff Pak if cold-starting wins",
                },
                "cache_warmth": {
                    "type": "string",
                    "enum": ["warm", "expired", "cold"],
                    "description": "Optional cache-warmth override for what-if checks",
                },
            },
        },
        handler=_handle_check_reroute,
        core=False,
    ),
    ToolDef(
        name="cache_audit",
        description=(
            "Run prompt-cache forensics over recent proxy requests: hit rate, client-vs-proxy "
            "cache origin breakdown, and top prefix invalidation causes."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "hours": {
                    "type": "integer",
                    "default": 24,
                    "description": "Lookback window in hours (default 24)",
                },
                "model": {
                    "type": "string",
                    "description": "Optional model substring filter",
                },
                "session_id": {
                    "type": "string",
                    "description": "Optional session ID filter",
                },
            },
        },
        handler=_handle_cache_audit,
        core=False,
    ),
    ToolDef(
        name="resolve_ctx",
        description=(
            "Tier-1 selective pull for a content-addressed ctx://<sha256> artifact from the "
            "operator-configured local TokenPak ContextStore with session ACL and SHA-256 "
            "verification. Requires a bound session; the recipient is that session. "
            "Read an object above max_bytes in parts: give offset 0, then each next_offset "
            "until eof."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "sha256": {
                    "type": "string",
                    "description": "64-hex SHA-256 digest or ctx://<sha256> reference",
                },
                "max_bytes": {
                    "type": "integer",
                    "default": 16384,
                    "description": "Maximum byte ceiling for selective pull (default 16384)",
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "description": "Read only a part, from this byte",
                },
                "length": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": _MAX_CTX_PART_BYTES,
                    "description": "Bytes of the part (16384 if not given)",
                },
            },
            "required": ["sha256"],
        },
        handler=_handle_resolve_ctx,
        core=False,
    ),
]


def active_tools(profile: str) -> list[ToolDef]:
    """Tools advertised for a companion profile.

    ``lean`` advertises only core tools; every other profile advertises the
    full registry. Derived from per-tool ``core`` metadata, never a separate
    name list, so registry changes cannot drift out of sync.
    """
    if profile == "lean":
        return [t for t in TOOLS if t.core]
    return list(TOOLS)
