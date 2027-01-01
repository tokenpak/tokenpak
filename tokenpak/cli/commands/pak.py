# SPDX-License-Identifier: Apache-2.0
"""``tokenpak pak`` CLI subcommand (PakRecall Phase 1, Beta 1).

Subcommands:
    create  <dir> --output       Package a directory into a Pak file (OSS)
    inspect <pak-id-or-file>     Show Pak metadata (read-only)
    export  <pak-id-or-file> -o  Extract Pak content + anchors to a directory
    import  <pak-file>           Install a Pak into the local store (OSS)
    migrate <pak-file> [-o]      Upgrade a legacy Pak file to the canonical schema
    plan    [preview|explain|report]
                                 Inspect the PakRecall recall foundation (OSS)
    status                       Diagnostic summary (always works)

Beta 1 OSS scope: ``create`` / ``import`` / ``export`` (file form) /
``inspect`` (file + ``pak:`` + ``vault:`` forms) round-trip in plain
JSON, and ``plan`` inspects the local recall store read-only. Vault Paks
are served by the OSS adapter. Encrypted Pak archives, the capture
pipeline, scoring, and ranked PakRecall automation are Pro features and
route through the ``tokenpak-paid`` daemon.

File-form schema: ``pak create`` writes ``schema_version: 2`` — the
canonical Pak wire contract (``tokenpak.tip.pak.Pak``) extended with
file-form fields (embedded anchor content, ``objective``, ``ttl_hint``,
``continuation_notes``, ``source_root``, ``token_estimate``, ``skipped``,
``checksum``). Legacy ``schema_version: 1`` files (which carried the
deprecated ``context`` subtype alias) remain fully readable by
``inspect`` / ``import`` / ``export`` and can be upgraded in place with
``pak migrate``.

Exit codes:
    0  success
    1  user-facing error (missing file, daemon required for action, etc.)
    2  argparse usage error (handled by argparse itself)
    4  config error (unused in Phase 1; reserved)
    5  internal error (uncaught exception in handler)

JSON output: --json on inspect + status emits the exact same payload
shapes as the corresponding /pak/v1/* HTTP endpoints — by design, so
fleet automation and dashboards see one canonical shape.
"""

from __future__ import annotations

import base64
import contextlib
import json
import re
import sqlite3
import sys
import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator, Optional, TypedDict, cast

if TYPE_CHECKING:
    from tokenpak.tip.pak import Pak

# Tokenpak imports are deferred into handlers to keep `tokenpak --help`
# fast (these contracts pull in the vault subsystem on import).


# ---------------------------------------------------------------------------
# Argparse builder — wired into _cli_core.build_parser via _build_pak_parser
# ---------------------------------------------------------------------------


def build_pak_parser(sub: Any) -> None:
    """Register the ``tokenpak pak`` subcommand and its actions on ``sub``.

    Called from :func:`tokenpak._cli_core.build_parser`. ``sub`` is the
    subparsers object returned by ``parser.add_subparsers(...)``.
    """
    p_pak = sub.add_parser(
        "pak",
        help="Inspect, export, import, and plan Pak files (PakRecall)",
        description=(
            "PakRecall OSS surface. Create/inspect/import/export Vault Paks "
            "and inspect the local recall foundation without Pro; other Pak "
            "subtypes and ranked recall require the tokenpak-paid daemon."
        ),
    )
    paksub = p_pak.add_subparsers(dest="pak_action", required=False)

    p_inspect = paksub.add_parser("inspect", help="Show Pak metadata (read-only)")
    p_inspect.add_argument(
        "pak_ref",
        help="Pak ID (e.g. 'vault:path#hash') or path to a Pak file",
    )
    p_inspect.add_argument("--json", action="store_true", help="Emit JSON instead of text")
    p_inspect.set_defaults(func=cmd_pak_inspect)

    p_export = paksub.add_parser("export", help="Extract Pak content + anchors to a directory")
    p_export.add_argument("pak_ref", help="Pak ID to export")
    p_export.add_argument("--output", "-o", required=True, help="Output directory")
    p_export.add_argument("--allow-secrets", action="store_true", help=_ALLOW_SECRETS_HELP)
    p_export.set_defaults(func=cmd_pak_export)

    p_create = paksub.add_parser(
        "create",
        help="Create a Pak file from a directory (OSS)",
        description=(
            "Package a directory into a Pak JSON file. The Pak captures "
            "anchor file content, objective/summary metadata, and a "
            "sha256 checksum. Encrypted Pak archives + capture pipeline "
            "are Pro features; plain JSON Paks are OSS Beta 1."
        ),
    )
    p_create.add_argument("source_dir", help="Directory to package")
    p_create.add_argument("--output", "-o", required=True, help="Output Pak file path")
    p_create.add_argument("--title", default="", help="Pak title (default: directory name)")
    p_create.add_argument("--objective", default="", help="Pak objective (free-form)")
    p_create.add_argument("--summary", default="", help="Pak summary (free-form)")
    p_create.add_argument(
        "--ttl",
        type=lambda text: text or " ",  # Given without a text: refused, not as if left out.
        help="Time after which `pak export` refuses this Pak: 12h, 7d, 2w",
    )
    p_create.add_argument(
        "--continuation-notes",
        default="",
        help="Notes for continuation (free-form)",
    )
    p_create.add_argument(
        "--include-content",
        action="store_true",
        default=True,
        help="Embed file content in the Pak (default: on; use --no-include-content to omit)",
    )
    p_create.add_argument(
        "--no-include-content",
        dest="include_content",
        action="store_false",
        help="Omit file content; only record paths + per-file sha256",
    )
    p_create.add_argument(
        "--max-bytes",
        type=int,
        default=2_000_000,
        help="Skip files larger than this when embedding content (default: 2 MiB)",
    )
    p_create.add_argument("--allow-secrets", action="store_true", help=_ALLOW_SECRETS_HELP)
    p_create.set_defaults(func=cmd_pak_create)

    p_import = paksub.add_parser(
        "import",
        help="Install a Pak file into the local store (OSS)",
        description=(
            "Copy a Pak file into the local Pak store under "
            "<TOKENPAK_HOME>/paks/ so it is discoverable by `pak inspect <id>`. "
            "Pro daemon adds encryption-at-rest + capture pipeline; OSS "
            "import is a plain copy with checksum verification."
        ),
    )
    p_import.add_argument("pak_file", help="Path to a Pak file to install")
    p_import.add_argument(
        "--force",
        action="store_true",
        help="Overwrite if a Pak with the same id is already installed",
    )
    p_import.set_defaults(func=cmd_pak_import)

    p_migrate = paksub.add_parser(
        "migrate",
        help="Upgrade a legacy Pak file to the canonical schema (OSS)",
        description=(
            "Rewrite a legacy (schema_version 1) Pak file in the canonical "
            "schema_version 2 form: deprecated subtype aliases resolve to "
            "their canonical names, anchors gain content-hash fields, and "
            "the checksum is recomputed. The pak_id is preserved and anchor "
            "content is unchanged. Files already in canonical form are left "
            "untouched."
        ),
    )
    p_migrate.add_argument("pak_file", help="Path to a Pak file to migrate")
    p_migrate.add_argument(
        "--output",
        "-o",
        default=None,
        help="Write the migrated Pak here (default: rewrite the file in place)",
    )
    p_migrate.set_defaults(func=cmd_pak_migrate)

    p_plan = paksub.add_parser(
        "plan",
        help="Inspect the PakRecall foundation; preview, explain, report (OSS)",
        description=(
            "Read-only consumer surface over the PakRecall foundation. "
            "Scoring and the capture pipeline remain Pro."
        ),
    )
    plan_sub = p_plan.add_subparsers(dest="pak_plan_action", required=False)

    p_plan_preview = plan_sub.add_parser(
        "preview", help="Dry-run preview of what PakRecall would surface"
    )
    p_plan_preview.add_argument(
        "--limit",
        type=int,
        default=10,
        help="Max Paks to surface (default: 10)",
    )
    p_plan_preview.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit JSON",
    )
    p_plan_preview.set_defaults(func=cmd_pak_plan_preview)

    p_plan_explain = plan_sub.add_parser("explain", help="Explain a single Pak's recall metadata")
    p_plan_explain.add_argument("pak_id", help="Pak id (e.g. pak:abcd1234…)")
    p_plan_explain.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit JSON",
    )
    p_plan_explain.set_defaults(func=cmd_pak_plan_explain)

    p_plan_report = plan_sub.add_parser(
        "report", help="Rollup of recall db + advisory vocab status"
    )
    p_plan_report.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit JSON",
    )
    p_plan_report.set_defaults(func=cmd_pak_plan_report)

    p_plan.set_defaults(func=lambda a: p_plan.print_help())

    p_status = paksub.add_parser("status", help="Show PakRecall readiness diagnostics")
    p_status.add_argument("--json", action="store_true", help="Emit JSON instead of text")
    p_status.set_defaults(func=cmd_pak_status)

    # Default — bare `tokenpak pak` prints help.
    p_pak.set_defaults(func=lambda a: p_pak.print_help())


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------


def cmd_pak_status(args: Any) -> int:
    """Emit the Pro-readiness diagnostic summary.

    Mirrors the GET /pak/v1/status payload — same field names, same
    types. Always exits 0 (status is informational, not pass/fail).
    """
    from tokenpak import _paths
    from tokenpak.licensing.daemon_probe import probe_daemon

    state, state_reason = probe_daemon()
    pak_recall_enabled = _read_pak_recall_enabled()
    pak_store_present = (
        _paths.under("pro", "state", "pak_recall").is_dir()
        or _paths.under("pro", "state", "multipak").is_dir()
    )
    vault_paks_indexed = _vault_block_count()
    promotion_candidates = _promotion_candidate_count()

    payload = {
        "daemon_state": state,
        "daemon_state_reason": state_reason,
        "pak_recall_enabled": pak_recall_enabled,
        "multipak_enabled": pak_recall_enabled,
        "pak_store_present": pak_store_present,
        "vault_paks_indexed": vault_paks_indexed,
        "promotion_candidates": promotion_candidates,
    }

    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2))
        return 0

    # Text rendering — uses the same emoji conventions as `tokenpak doctor`
    # (✅ ready, ⚠️ partial, ❌ unavailable).
    print("PakRecall status")
    print("────────────────")
    daemon_icon = "✅" if state == "active" else "❌"
    print(f"{daemon_icon} Daemon state           : {state}")
    print(f"   Daemon state reason    : {state_reason}")
    enabled_icon = "✅" if pak_recall_enabled else "⚠️"
    print(f"{enabled_icon} pak_recall.enabled     : {pak_recall_enabled}")
    store_icon = "✅" if pak_store_present else "⚠️"
    print(f"{store_icon} Pak store present      : {pak_store_present}")
    print(f"📦 Vault Paks indexed     : {vault_paks_indexed}")
    print(f"📦 Promotion candidates   : {promotion_candidates}")
    if state == "unavailable":
        print()
        print(
            "ℹ️  Pro daemon not installed — Vault Pak inspection still works "
            "via the OSS adapter. Install TokenPak Pro (not on PyPI) for the full surface."
        )
    return 0


def cmd_pak_inspect(args: Any) -> int:
    """Inspect a Pak by ID or file path.

    Vault Paks (``vault:<block-id>``) are served by the OSS adapter.
    Other subtypes require the daemon — Phase 1 returns a clear error.
    """
    pak_ref: str = args.pak_ref
    as_json: bool = getattr(args, "json", False)

    # Path form: read Pak from disk (JSON file).
    if "/" in pak_ref or pak_ref.endswith(".pak") or pak_ref.endswith(".json"):
        return _inspect_from_file(pak_ref, as_json=as_json)

    # ID form: dispatch by prefix.
    if pak_ref.startswith("vault:"):
        return _inspect_vault_id(pak_ref, as_json=as_json)

    # OSS local store: resolve `pak:<short>` ids written by `pak create` /
    # installed by `pak import` into <TOKENPAK_HOME>/paks/.
    if pak_ref.startswith("pak:"):
        from tokenpak import _paths

        candidate = _store_pak_file(_paths.under("paks"), pak_ref)
        if candidate is None:
            msg = f"invalid pak id {pak_ref!r}: {_STORE_PAK_ID_RULE}"
            if as_json:
                print(json.dumps({"error": "invalid_pak_id", "detail": msg}))
            else:
                print(f"✗ tokenpak pak inspect — {msg}", file=sys.stderr)
            return 1
        if candidate.exists():
            return _inspect_from_file(str(candidate), as_json=as_json)
        msg = f"pak not installed: {pak_ref} (looked under {candidate})"
        if as_json:
            print(json.dumps({"error": "pak_not_found", "detail": msg}))
        else:
            print(f"✗ tokenpak pak inspect — {msg}", file=sys.stderr)
        return 1

    # Daemon-required subtypes (interaction:, decision:, recall:, handoff:)
    return _emit_pro_required(
        f"Pak {pak_ref!r} requires the Pro daemon — non-Vault subtypes are "
        "encrypted at rest in <TOKENPAK_HOME>/pro/state/pak_recall/.",
        as_json=as_json,
    )


_ALLOW_SECRETS_HELP = "Write the Pak also if it holds a provider key, a cloud key or a private key"


def _pak_texts(place: str, node: Any) -> Iterator[tuple[str, str]]:
    """Each text of a Pak with the file or the field that it is in."""
    if isinstance(node, str):
        yield place, node
    elif isinstance(node, list):
        for item in node:
            yield from _pak_texts(place, item)
    elif isinstance(node, dict):
        path = node.get("path")
        if isinstance(path, str) and path:
            place = path
        for key, value in node.items():
            yield place or "a field name", key
            if key == "content" and node.get("encoding") == "base64" and isinstance(value, str):
                yield place, value  # `pak.json` holds it as it is.
                with contextlib.suppress(ValueError):
                    value = base64.b64decode(value).decode("latin-1")
            elif key != "content" and isinstance(value, str):
                value = f'"{key}": "{value}"'  # Some rules need the name of the field.
            yield from _pak_texts(place or key, value)


def _without_files(payload: Any) -> Any:
    """A Pak without the text of its files, which is the largest part and was read before."""
    anchors = payload.get("anchors") if isinstance(payload, dict) else None
    if not isinstance(anchors, list):
        return payload
    rest = [
        {**a, "content": ""} if isinstance(a, dict) and isinstance(a.get("content"), str) else a
        for a in anchors
    ]
    return {**payload, "anchors": rest}


def _narrow(text: str) -> str:
    """UTF-16 *text* as plain text: a run of zero bytes was a zero character, a single one goes."""
    return re.sub("\0(\0?)\0*", r"\1", text)


@lru_cache(maxsize=256)  # One file can have very many matches.
def _shown(text: str) -> str:
    """*text* of a Pak for the terminal: on one line and without a secret."""
    from tokenpak.cli._spend import display_field
    from tokenpak.proxy._retention_policy import _redact_export_value as redact

    return display_field(redact(redact(_narrow(redact(text))).replace("\0", "")))


#: What ``--ttl`` takes. Not ``6m``: that can be minutes or months.
_TTL = re.compile(r"(?ai)\s*(\d+)\s*(s|h|d|w|(?:second|hour|day|week)s?)\s*")
_TTL_UNITS = {"s": "seconds", "h": "hours", "d": "days", "w": "weeks"}


def _end_of_ttl(ttl: str, created_at: str) -> str:
    """The end of a Pak with this ``--ttl``, or "" if the text gives none."""
    from datetime import datetime, timedelta

    span = _TTL.fullmatch(ttl)
    try:
        length = timedelta(**{_TTL_UNITS[span[2][0].lower()]: int(span[1])} if span else {})
        end = datetime.fromisoformat(created_at) + length
    except (ValueError, OverflowError):  # Too long for a time.
        return ""
    return f"{end:%Y-%m-%dT%H:%M:%SZ}" if length else ""


def _not_for_export(payload: dict[str, Any], destination: str) -> str:
    """Why this Pak is not exported: its privacy class is unknown, or its end is over.

    Only ``export_ends_at`` is an end. The ``ttl_hint`` alone, or the ``ttl`` of an older Pak,
    was given as a note.
    """
    from datetime import datetime, timezone

    from tokenpak.proxy._retention_policy import check_transfer_allowed

    privacy = payload.get("privacy") or {}
    privacy_class = privacy.get("class", "local_only") if isinstance(privacy, dict) else privacy
    if not check_transfer_allowed(
        "", destination=destination, recipient_scope="export", privacy_class=str(privacy_class)
    ).allowed:
        return f"this Pak has an unknown privacy class: {_shown(str(privacy_class))}."
    if "export_ends_at" not in payload:
        return ""
    try:
        end = datetime.fromisoformat(str(payload["export_ends_at"]))
        end = (end if end.tzinfo else end.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return "the end of this Pak is not a time (export_ends_at)."
    if end > datetime.now(timezone.utc):
        return ""
    return f"this Pak ended on {end:%Y-%m-%d %H:%M} UTC."


def _pak_refused(command: str, args: Any, payload: Any) -> bool:
    """Say why this Pak is not written: a wrong scanner mode, a Pak that is not for export, or
    a key in *payload*.

    What only looks like a secret gives a warning.
    """
    from tokenpak.proxy._retention_policy import (
        _dlp_mode_error,
        _high_confidence_scanner,
        _keys_in,
    )

    error = _dlp_mode_error()
    if error is not None:
        print(f"✗ tokenpak pak {command} — {error} Nothing was written.", file=sys.stderr)
        return True
    if command == "export" and isinstance(payload, dict):
        reason = _not_for_export(payload, str(getattr(args, "output", "")))
        if reason:
            print(f"✗ tokenpak pak export — {reason} Nothing was written.", file=sys.stderr)
            return True
    if getattr(args, "allow_secrets", False):
        return False
    scanner = _high_confidence_scanner()
    found: dict[tuple[str, str], bool] = {}
    for place, text in _pak_texts("", payload):
        # A zero byte can end a record, belong to UTF-16, or stand in a key.
        forms = (
            text.replace("\0", "\n"),
            _narrow(text).replace("\0", "\n"),
            text.replace("\0", ""),
        )
        for form in dict.fromkeys(forms):
            for match in scanner.scan_request_text(form):
                item = (_shown(place), match.rule_id)
                found[item] = found.get(item, False) or match._is_key
            # Also between marks, or in JSON in a text.
            for rule, is_key in _keys_in(form, relaxed=True):
                if is_key:
                    found[(_shown(place), rule)] = True
    if not any(found.values()):  # The name can be some levels above the key.
        for rule, is_key in _keys_in(_without_files(payload), relaxed=True):
            if is_key:
                found[("the Pak", rule)] = True
    keys = [item for item, is_key in found.items() if is_key]
    if keys:
        print(f"✗ tokenpak pak {command} — keys found. Nothing was written.", file=sys.stderr)
    elif found:
        print(f"⚠️  tokenpak pak {command} — these look like secrets:", file=sys.stderr)
    for place, rule in keys or found:
        print(f"   {place}: {rule}", file=sys.stderr)
    if keys:
        print("   Remove them, or use --allow-secrets to write the Pak with them.", file=sys.stderr)
    elif found:
        print("   The Pak holds them. Check them before you share it.", file=sys.stderr)
    return bool(keys)


def _make_export_dir(out_dir: Path) -> bool:
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(
            f"✗ tokenpak pak export — cannot create output directory: {_shown(str(exc))}",
            file=sys.stderr,
        )
        return False
    return True


def _already(files: list[Path]) -> str:
    """The end of a refusal: which files were written before it."""
    names = [_shown(str(path)) for path in files[:3]]
    names += [f"{len(files) - 3} more"] if len(files) > 3 else []
    return f" Already written: {', '.join(names)}." if names else ""


def _or_refused(command: str, run: Callable[[Any, list[Path]], int], args: Any) -> int:
    """*run*, with a refusal in one line for each error of a file that it does not handle.

    A traceback would show the path as it was typed. *run* adds each file that it has written.
    """
    files: list[Path] = []
    try:
        return run(args, files)
    except BrokenPipeError:  # No file: the reader of the output has ended.
        raise
    except OSError as exc:
        reason = f"{_shown(str(exc))}.{_already(files)}"
        print(f"✗ tokenpak pak {command} — file error: {reason}", file=sys.stderr)
        return 1


def cmd_pak_export(args: Any) -> int:
    """Export a Pak to a directory.

    Three forms supported in Beta 1:
      - ``vault:<block-id>`` — Vault Pak (read-only, no anchor content)
      - ``pak:<short>`` — Pak installed in the local store via ``pak import``
      - ``<path>`` — file-form Pak on disk (.pak.json or arbitrary path)

    The Pro daemon adds encrypted-Pak export; OSS handles plain forms.
    """
    return _or_refused("export", _export_pak, args)


def _export_pak(args: Any, files: list[Path]) -> int:
    pak_ref: str = args.pak_ref
    output: str = args.output

    # A local-store id is checked before the output directory is created.
    store_candidate: Optional[Path] = None
    if pak_ref.startswith("pak:"):
        from tokenpak import _paths

        store_candidate = _store_pak_file(_paths.under("paks"), pak_ref)
        if store_candidate is None:
            print(
                f"✗ tokenpak pak export — invalid pak id {_shown(pak_ref)!r}: {_STORE_PAK_ID_RULE}",
                file=sys.stderr,
            )
            return 1

    out_dir = Path(output)

    # Vault form
    if pak_ref.startswith("vault:"):
        pak = _resolve_vault_pak(pak_ref)
        if pak is None:
            print(
                f"✗ tokenpak pak export — vault block not indexed: {_shown(pak_ref)}",
                file=sys.stderr,
            )
            return 1
        if _pak_refused("export", args, pak.to_dict()) or not _make_export_dir(out_dir):
            return 1
        pak_json_path = out_dir / "pak.json"
        pak_json_path.write_text(json.dumps(pak.to_dict(), indent=2))
        files.append(pak_json_path)
        print(f"✅ Exported Vault Pak → {_shown(str(pak_json_path))}")
        print(
            "ℹ️  Anchors not included (Vault Paks reference source files directly; "
            "use `tokenpak vault block <id>` to fetch source content)."
        )
        return 0

    # Local-store id form → resolve to file
    if store_candidate is not None:
        if not store_candidate.exists():
            print(
                f"✗ tokenpak pak export — pak not installed: {_shown(pak_ref)}",
                file=sys.stderr,
            )
            return 1
        return _export_file_pak(str(store_candidate), out_dir, args, files)

    # Path form — file-on-disk Pak
    if "/" in pak_ref or pak_ref.endswith(".pak") or pak_ref.endswith(".json"):
        return _export_file_pak(pak_ref, out_dir, args, files)

    return _emit_pro_required(
        f"Exporting Pak {_shown(pak_ref)!r} requires the Pro daemon.",
        as_json=False,
    )


#: Longest store file stem, in characters, before ``.pak.json``.
_STORE_PAK_STEM_MAX = 200

#: Characters other than letters, digits and combining marks that a store
#: file stem may contain. Vault Pak ids (``vault:<relpath>#<hash8>``) need
#: ``#``, ``.``, spaces and the punctuation found in note file names.
_STORE_PAK_STEM_EXTRA = frozenset(" ._-#@+,=()[]'&!~")

#: File names that Windows reserves for devices, with or without an extension.
_WINDOWS_RESERVED_STEMS = frozenset(
    {"con", "prn", "aux", "nul"} | {f"com{i}" for i in range(10)} | {f"lpt{i}" for i in range(10)}
)

_STORE_PAK_ID_RULE = (
    "a Pak id is stored as <id>.pak.json with ':' and '/' replaced by '_'; that "
    f"name must be 1 to {_STORE_PAK_STEM_MAX} letters, digits, spaces or "
    "\"._-#@+,=()[]'&!~\", start with a letter, digit or '_', not end in '.' or "
    "a space, not contain '..', and not be a device name such as 'con'"
)


def _store_pak_stem(pak_id: object) -> Optional[str]:
    """Return the store file stem for ``pak_id``, or ``None`` if it is unsafe.

    The stem replaces ``:`` and ``/`` with ``_``, the names earlier versions
    wrote: ``pak:x`` is ``pak_x``, ``vault:notes/a.md#abc12345`` is
    ``vault_notes_a.md#abc12345`` and ``journal:s:42`` is ``journal_s_42``.
    The stem may hold only Unicode letters, digits and combining marks plus
    :data:`_STORE_PAK_STEM_EXTRA`, so a backslash, a drive colon, a control
    character, a lone surrogate and the characters Windows forbids are refused.
    """
    if not isinstance(pak_id, str):
        return None
    stem = pak_id.replace(":", "_").replace("/", "_")
    if not stem or len(stem) > _STORE_PAK_STEM_MAX or ".." in stem:
        return None
    first = stem[0]
    if not (first == "_" or unicodedata.category(first)[0] in "LN"):
        return None
    if stem[-1] in ". ":
        return None
    for ch in stem:
        if ch not in _STORE_PAK_STEM_EXTRA and unicodedata.category(ch)[0] not in "LNM":
            return None
    if stem.split(".", 1)[0].rstrip(" ").lower() in _WINDOWS_RESERVED_STEMS:
        return None
    if len(stem.encode("utf-8")) > 240:
        return None
    return stem


def _store_pak_file(store_dir: Path, pak_id: object) -> Optional[Path]:
    """Return ``<store_dir>/<stem>.pak.json`` for a safe Pak id, or ``None``.

    See :func:`_store_pak_stem` for the id rule. The file must also resolve
    inside ``store_dir``, so a store file that is a symlink to another
    location is refused.
    """
    stem = _store_pak_stem(pak_id)
    if stem is None:
        return None
    candidate = store_dir / f"{stem}.pak.json"
    try:
        if not candidate.resolve().is_relative_to(store_dir.resolve()):
            return None
    except (OSError, ValueError, RuntimeError):
        return None
    return candidate


def _within_dir(base: Path, rel: str) -> bool:
    """True iff ``base / rel`` stays inside ``base`` after resolution.

    Pak anchor paths are untrusted input. An absolute ``rel`` (``/etc/x``)
    or one that climbs out (``../x``) must never write outside the chosen
    export directory. Reject absolute paths pre-join, then resolve and
    confirm containment (``is_relative_to`` is available on the 3.10 floor).
    """
    if Path(rel).is_absolute():
        return False
    base_resolved = base.resolve()
    return (base_resolved / rel).resolve().is_relative_to(base_resolved)


def _export_file_pak(
    path: str, out_dir: Path, args: Any = None, files: Optional[list[Path]] = None
) -> int:
    """Write a file-form Pak's anchors back to ``out_dir``.

    Embedded utf-8 content is restored verbatim; base64 anchors are
    decoded to bytes; reference-only anchors (no ``content`` field) are
    listed but skipped with a notice.
    """
    files = [] if files is None else files
    p = Path(path)
    if not p.exists():
        print(f"✗ tokenpak pak export — file not found: {_shown(str(path))}", file=sys.stderr)
        return 1
    try:
        payload = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:  # Also a file that is no text.
        reason = _shown(str(exc))
        print(f"✗ tokenpak pak export — cannot parse Pak file: {reason}", file=sys.stderr)
        return 1

    if _pak_refused("export", args, payload) or not _make_export_dir(out_dir):
        return 1
    pak_json = out_dir / "pak.json"
    pak_json.write_text(json.dumps(payload, indent=2))
    files.append(pak_json)
    anchors = payload.get("anchors") or []
    written = 0
    skipped = 0
    for anchor in anchors:
        rel = anchor.get("path")
        content = anchor.get("content")
        encoding = anchor.get("encoding", "utf-8")
        if not rel or content is None:
            skipped += 1
            continue
        # A1 (codex-review-1): contain writes within out_dir — reject an
        # absolute or ``..``-traversing anchor path before it can escape.
        if not _within_dir(out_dir, rel):
            print(
                f"⚠️  Skipped unsafe anchor path (escapes export dir): {_shown(str(rel))}",
                file=sys.stderr,
            )
            skipped += 1
            continue
        target = out_dir / rel
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:  # Stop: the folder holds other files than this Pak expects.
            print(
                f"✗ tokenpak pak export — cannot make the folder of {_shown(rel)}: "
                f"{exc.strerror or type(exc).__name__}.{_already(files)}",
                file=sys.stderr,
            )
            return 1
        try:
            if encoding == "base64":
                target.write_bytes(base64.b64decode(content))
            else:
                # Anchor hashes cover the original bytes. Translating LF to
                # the local line ending would also double CR in a CRLF pair.
                target.write_bytes(content.encode("utf-8"))
            written += 1
            files.append(target)
        except OSError as exc:
            print(
                f"⚠️  Could not write {_shown(rel)}: {exc.strerror or type(exc).__name__}",
                file=sys.stderr,
            )
            skipped += 1
    print(f"✅ Exported Pak {_shown(str(payload.get('pak_id', '?')))} → {_shown(str(out_dir))}")
    print(f"   files written: {written}  skipped: {skipped}  metadata: {_shown(str(pak_json))}")
    return 0


def cmd_pak_create(args: Any) -> int:
    """Package a directory into a Pak JSON file (OSS Beta 1).

    The Pak file is JSON with embedded anchor content (when small enough)
    or path+hash references (when --no-include-content or oversized).
    Pro encryption-at-rest + capture pipeline are additive; plain JSON
    is the OSS substrate.

    Emits ``schema_version: 2``: the canonical Pak wire contract (built
    through :class:`tokenpak.tip.pak.Pak` so the shape cannot drift from
    the contract) plus the file-form extension fields. The subtype is the
    canonical ``recall`` — the ruled resolution of the retired ``context``
    alias — never a deprecated name.
    """
    return _or_refused("create", _create_pak, args)


def _create_pak(args: Any, files: list[Path]) -> int:
    import hashlib

    from tokenpak.tip.pak import (
        Pak,
        PakAuthority,
        PakConfidence,
        PakRetentionPolicy,
        PakScope,
        PakSource,
        PakSourceType,
        PakStatus,
        PakSubtype,
        default_retention_for,
    )

    src = Path(args.source_dir).expanduser()
    out = Path(args.output).expanduser()

    if not src.exists() or not src.is_dir():
        print(
            f"✗ tokenpak pak create — source directory not found: {_shown(str(src))}",
            file=sys.stderr,
        )
        return 1

    created_at = _utc_now_iso()
    ends_at = _end_of_ttl(args.ttl, created_at) if args.ttl else ""
    if args.ttl and not ends_at:
        print(
            "✗ tokenpak pak create — --ttl takes a number of seconds, hours, days or weeks, "
            "for example 12h, 7d or 2w. Nothing was written.",
            file=sys.stderr,
        )
        return 1

    title = args.title or src.name
    include_content: bool = bool(getattr(args, "include_content", True))
    max_bytes: int = int(getattr(args, "max_bytes", 2_000_000))

    anchors: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for path in sorted(src.rglob("*")):
        # A2 (codex-review-1): never follow symlinks — a link to e.g.
        # /etc/hostname would otherwise be read as a file and its target
        # content embedded into the Pak. Skip before the is_file() probe.
        if path.is_symlink():
            continue
        if not path.is_file():
            continue
        if any(part.startswith(".") for part in path.relative_to(src).parts):
            continue
        # A Pak may be created on Windows and restored on a POSIX host.
        rel = path.relative_to(src).as_posix()
        try:
            data = path.read_bytes()
        except OSError as exc:
            skipped.append({"path": rel, "reason": f"read_error: {exc}"})
            continue
        sha = hashlib.sha256(data).hexdigest()
        # Canonical anchor record (anchor_id / source_hash / snippet_available
        # per the Pak contract) extended with the file-form fields that make
        # the payload self-contained (path / bytes / content / encoding).
        anchor: dict[str, Any] = {
            "anchor_id": sha[:16],
            "source_hash": sha,
            "snippet_available": False,
            "path": rel,
            "bytes": len(data),
        }
        if include_content and len(data) <= max_bytes:
            try:
                anchor["content"] = data.decode("utf-8")
                anchor["encoding"] = "utf-8"
            except UnicodeDecodeError:
                anchor["content"] = base64.b64encode(data).decode("ascii")
                anchor["encoding"] = "base64"
            anchor["snippet_available"] = True
        elif include_content:
            skipped.append({"path": rel, "reason": f"oversized: {len(data)}>{max_bytes}"})
        anchors.append(anchor)

    # The retired file-form subtype ("context") is a deprecated alias whose
    # canonical resolution is "recall" — emit the canonical name so created
    # Paks never carry a value the contract is migrating away from.
    subtype = PakSubtype.RECALL
    core = Pak(
        pak_id="pak:unassigned",  # replaced below once the checksum exists
        pak_type=subtype,
        title=title,
        summary=args.summary or "",
        scope=PakScope(),
        source=PakSource(
            platform="tokenpak-cli",
            source_type=PakSourceType.FILE,
            created_at=created_at,
            source_hash=_aggregate_source_hash(anchors),
        ),
        status=PakStatus.PROPOSED,
        authority=PakAuthority.FILE_SOURCE,
        confidence=PakConfidence.HIGH,
        retention=PakRetentionPolicy(ttl=default_retention_for(subtype)),
    )
    pak_payload: dict[str, Any] = core.to_dict()
    del pak_payload["pak_id"]
    pak_payload["anchors"] = anchors
    pak_payload.update(
        {
            "schema_version": 2,
            "objective": args.objective,
            "ttl_hint": args.ttl or "",
            **({"export_ends_at": ends_at} if ends_at else {}),
            "continuation_notes": getattr(args, "continuation_notes", ""),
            "source_root": str(src),
            "skipped": skipped,
            "token_estimate": _estimate_tokens(anchors),
        }
    )
    pak_payload["checksum"] = _compute_checksum(pak_payload)
    pak_id = _derive_pak_id(pak_payload["checksum"])
    pak_payload["pak_id"] = pak_id
    if _pak_refused("create", args, pak_payload):
        return 1

    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(pak_payload, indent=2))
        files.append(out)
    except OSError as exc:
        print(
            f"✗ tokenpak pak create — cannot write output: {_shown(str(exc))}",
            file=sys.stderr,
        )
        return 1

    print(f"✅ Created Pak {pak_id} → {_shown(str(out))}")
    print(
        f"   anchors: {len(anchors)}  skipped: {len(skipped)}  "
        f"checksum: {pak_payload['checksum'][:24]}…"
    )
    if skipped:
        print(f"ℹ️  {len(skipped)} file(s) skipped — see Pak 'skipped' field for details.")
    return 0


def cmd_pak_import(args: Any) -> int:
    """Install a Pak file into the local store (OSS Beta 1).

    Verifies the Pak's checksum, copies the file to
    ``<TOKENPAK_HOME>/paks/<pak_id>.pak.json``, and registers it for
    discovery by ``pak inspect <pak_id>``. Pro daemon would add
    encryption-at-rest + capture-pipeline ingest; OSS does the plain
    copy.
    """
    import shutil

    from tokenpak import _paths

    src = Path(args.pak_file).expanduser()
    if not src.exists() or not src.is_file():
        print(
            f"✗ tokenpak pak import — file not found: {src}",
            file=sys.stderr,
        )
        return 1

    try:
        payload = json.loads(src.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(
            f"✗ tokenpak pak import — cannot parse Pak file: {exc}",
            file=sys.stderr,
        )
        return 1

    if not isinstance(payload, dict):
        print(
            "✗ tokenpak pak import — Pak file is not a JSON object",
            file=sys.stderr,
        )
        return 1

    # Signed tokenpak.local.handoff.v2 envelopes MUST pass cryptographic Ed25519
    # signature and receiver trust verification BEFORE installation, refuse
    # symlinks/junctions before resolve(), and install under a 1:1 SHA-256
    # collision-free filename so exact-ID discovery works without collisions.
    if payload.get("profile") == "tokenpak.local.handoff.v2":
        import os

        from tokenpak.context.bridge import (
            _is_link_or_junction,
            _manifest_filename,
            _safe_exact_manifest_id,
        )
        from tokenpak.core._verified_json import parse_json as _strict_parse
        from tokenpak.core.atomic_config_io import SymlinkPolicy, atomic_write_text
        from tokenpak.protocol.handoff_v2 import (
            HandoffManifestV2,
            SignedHandoffEnvelopeV2,
            verify_handoff_v2,
        )
        from tokenpak.protocol.signer import ReceiverTrustStore

        trust_env = (os.environ.get("TOKENPAK_HANDOFF_TRUST_FILE") or "").strip()
        trust_path = (
            Path(trust_env) if trust_env else _paths.under("companion", "handoffs", "trust.json")
        )
        if not trust_path.is_file() or _is_link_or_junction(trust_path):
            print(
                f"✗ tokenpak pak import — receiver trust store required to verify signed v2 "
                f"handoff ({trust_path} not found; set TOKENPAK_HANDOFF_TRUST_FILE)",
                file=sys.stderr,
            )
            return 1

        try:
            trust = ReceiverTrustStore.load(trust_path)
            env = SignedHandoffEnvelopeV2.from_dict(payload)
            raw_manifest = HandoffManifestV2.from_dict(_strict_parse(env.wire))
            exact_id = _safe_exact_manifest_id(raw_manifest.manifest_id)
            manifest = verify_handoff_v2(
                env,
                trust=trust,
                expected_project=raw_manifest.scope_project,
                expected_workspace=raw_manifest.workspace,
                expected_recipient=raw_manifest.recipient,
            )
        except Exception as exc:
            print(
                f"✗ tokenpak pak import — signed v2 handoff verification failed: {exc}",
                file=sys.stderr,
            )
            return 1

        store_dir = _paths.write_under("paks")
        if _is_link_or_junction(store_dir):
            print(
                f"✗ tokenpak pak import — refusing symlinked/junctioned paks directory: {store_dir}",
                file=sys.stderr,
            )
            return 1
        store_dir.mkdir(parents=True, exist_ok=True)
        raw_target = store_dir / _manifest_filename(exact_id)
        if _is_link_or_junction(raw_target):
            print(
                f"✗ tokenpak pak import — refusing symlinked destination: {raw_target}",
                file=sys.stderr,
            )
            return 1
        if not raw_target.resolve().is_relative_to(store_dir.resolve()):
            print(
                f"✗ tokenpak pak import — invalid manifest_id {exact_id!r}",
                file=sys.stderr,
            )
            return 1
        if raw_target.exists() and not getattr(args, "force", False):
            print(
                f"✗ tokenpak pak import — already installed: {raw_target} (use --force to overwrite)",
                file=sys.stderr,
            )
            return 1
        atomic_write_text(
            raw_target,
            json.dumps(env.to_dict(), sort_keys=True, indent=2) + "\n",
            symlink_policy=SymlinkPolicy.REFUSE,
            mode=0o600,
        )
        print(f"✅ Imported verified signed v2 handoff {manifest.manifest_id} → {raw_target}")
        print(f"   signature & wire sha256 verified: {env.manifest_sha256[:24]}…")
        return 0

    declared = payload.get("checksum", "")
    if declared and not isinstance(declared, str):
        print(
            "✗ tokenpak pak import — the Pak's checksum is not a string",
            file=sys.stderr,
        )
        return 1
    actual = _compute_checksum(payload)
    if declared and declared != actual:
        print(
            f"✗ tokenpak pak import — checksum mismatch (declared {declared[:20]}…, "
            f"computed {actual[:20]}…)",
            file=sys.stderr,
        )
        return 1

    pak_id = payload.get("pak_id") or _derive_pak_id(actual)
    store_dir = _paths.write_under("paks")
    # The id names the installed file, so it is checked before anything is
    # created: a crafted id must not leave the store (``../``, ``..\\``, ``C:``).
    target = _store_pak_file(store_dir, pak_id)
    if target is None:
        print(
            f"✗ tokenpak pak import — invalid pak_id {pak_id!r}: {_STORE_PAK_ID_RULE}",
            file=sys.stderr,
        )
        return 1
    store_dir.mkdir(parents=True, exist_ok=True)

    if target.exists() and not getattr(args, "force", False):
        print(
            f"✗ tokenpak pak import — already installed: {target} (use --force to overwrite)",
            file=sys.stderr,
        )
        return 1

    shutil.copyfile(src, target)
    print(f"✅ Imported Pak {pak_id} → {target}")
    # A5 (codex-review-1): only claim "verified" when there was a declared
    # checksum to verify against (a mismatch already returned above). With no
    # declared checksum nothing was verified — say so rather than imply trust.
    if declared:
        print(f"   checksum verified: {actual[:24]}…")
    else:
        print(
            "   checksum computed (Pak carries no declared checksum to "
            f"verify against): {actual[:24]}…"
        )
    _, is_legacy_form = upgrade_pak_payload(payload)
    if is_legacy_form:
        print(f"ℹ️  Legacy Pak schema — upgrade the source file with: tokenpak pak migrate {src}")
    print(f"   inspect with: tokenpak pak inspect {target}")
    return 0


def cmd_pak_migrate(args: Any) -> int:
    """Upgrade a legacy Pak file to the canonical schema (schema_version 2).

    Integrity-gated: when the file declares a checksum it is verified
    BEFORE migration, so a tampered file cannot be laundered into a fresh
    valid checksum. The original ``pak_id`` is preserved (store identity
    survives migration); the checksum is recomputed over the migrated
    body. Anchor content is carried over unchanged. Files already in
    canonical form are left untouched.
    """
    src = Path(args.pak_file).expanduser()
    if not src.exists() or not src.is_file():
        print(f"✗ tokenpak pak migrate — file not found: {src}", file=sys.stderr)
        return 1

    try:
        payload = json.loads(src.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"✗ tokenpak pak migrate — cannot parse Pak file: {exc}", file=sys.stderr)
        return 1

    if not isinstance(payload, dict):
        print("✗ tokenpak pak migrate — Pak file is not a JSON object", file=sys.stderr)
        return 1

    declared = payload.get("checksum", "")
    if declared:
        actual = _compute_checksum(payload)
        if declared != actual:
            print(
                f"✗ tokenpak pak migrate — checksum mismatch (declared {declared[:20]}…, "
                f"computed {actual[:20]}…); refusing to migrate a tampered file",
                file=sys.stderr,
            )
            return 1

    upgraded, changed = upgrade_pak_payload(payload)
    out = Path(args.output).expanduser() if getattr(args, "output", None) else src

    if not changed:
        if out != src:
            try:
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text(json.dumps(upgraded, indent=2))
            except OSError as exc:
                print(
                    f"✗ tokenpak pak migrate — cannot write output: {exc}",
                    file=sys.stderr,
                )
                return 1
        print(f"✅ Pak already in canonical form — nothing to migrate: {src}")
        return 0

    new_checksum = _compute_checksum(upgraded)
    upgraded["checksum"] = new_checksum
    pak_id = payload.get("pak_id") or _derive_pak_id(new_checksum)
    upgraded["pak_id"] = pak_id

    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        # Write-then-replace so an interrupted migration never leaves a
        # half-written Pak where a valid one used to be.
        tmp = out.with_name(out.name + ".tmp")
        tmp.write_text(json.dumps(upgraded, indent=2))
        tmp.replace(out)
    except OSError as exc:
        print(f"✗ tokenpak pak migrate — cannot write output: {exc}", file=sys.stderr)
        return 1

    print(f"✅ Migrated Pak {pak_id} → {out}")
    print(f"   subtype : {payload.get('pak_type', '?')} → {upgraded['pak_type']}")
    print(f"   checksum: {(declared or '(none)')[:24]}… → {new_checksum[:24]}…")
    print("   pak_id preserved; anchor content unchanged.")
    return 0


def upgrade_pak_payload(payload: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Normalize a Pak payload to the canonical (schema_version 2) file form.

    Pure and idempotent: returns ``(payload_copy, changed)``. Payloads
    already canonical — ``schema_version >= 2`` files, or canonical wire
    payloads from ``Pak.to_dict()`` / the vault adapter — come back
    unchanged with ``changed=False``. Legacy schema_version-1 file-form
    payloads are upgraded:

    - deprecated subtype aliases resolve to their canonical names
    - ``scope`` becomes the canonical ``user``/``project``/``topic``
      record; the legacy ``scope.source_root`` moves to top level
    - ``ttl`` (free-form hint) is renamed ``ttl_hint`` (the canonical
      ``retention.ttl`` bucket is a separate, enumerated field)
    - anchors gain ``anchor_id`` / ``source_hash`` / ``snippet_available``
      (the legacy per-file ``sha256`` key becomes ``source_hash``)
    - canonical ``source`` / ``status`` / ``authority`` / ``confidence`` /
      ``retention`` / ``privacy`` / ``relationships`` records are added

    ``checksum`` and ``pak_id`` are NOT recomputed here — rewriting files
    is ``pak migrate``'s job (it recomputes the checksum and preserves the
    original ``pak_id``). Display callers use this purely in memory.
    """
    import warnings

    from tokenpak.tip.pak import (
        PakAuthority,
        PakConfidence,
        PakPrivacyClass,
        PakStatus,
        PakSubtype,
        default_retention_for,
    )

    sv = payload.get("schema_version")
    if isinstance(sv, int) and sv >= 2:
        return dict(payload), False
    if sv is None and (
        isinstance(payload.get("source"), dict)
        and payload.get("status") is not None
        and payload.get("authority") is not None
    ):
        # Canonical wire form (``Pak.to_dict()``): no schema_version, but
        # the canonical sub-records are present. Nothing to upgrade.
        return dict(payload), False

    up = dict(payload)
    up["schema_version"] = 2

    raw_type = str(up.get("pak_type") or PakSubtype.RECALL.value)
    try:
        with warnings.catch_warnings():
            # The alias resolution below IS the migration — surfacing the
            # DeprecationWarning here would warn users for doing the fix.
            warnings.simplefilter("ignore", DeprecationWarning)
            subtype = PakSubtype.parse(raw_type)
        up["pak_type"] = subtype.value
    except ValueError:
        # Unknown subtype string: keep it verbatim (receivers fall back
        # gracefully on unknown subtypes); retention defaults below use
        # the recall bucket.
        subtype = PakSubtype.RECALL
        up["pak_type"] = raw_type

    old_scope = up.get("scope") if isinstance(up.get("scope"), dict) else {}
    source_root = (old_scope or {}).get("source_root") or up.get("source_root")
    up["scope"] = {"user": None, "project": None, "topic": None}
    if source_root:
        up["source_root"] = str(source_root)

    if "ttl" in up:
        hint = up.pop("ttl")
        if hint and not up.get("ttl_hint"):
            up["ttl_hint"] = hint

    new_anchors: list[dict[str, Any]] = []
    for a in up.get("anchors") or []:
        if not isinstance(a, dict):
            continue
        na = dict(a)
        sha = str(na.pop("sha256", "") or na.get("source_hash", "") or "")
        na["source_hash"] = sha
        na.setdefault("anchor_id", sha[:16] if sha else str(na.get("path", "")))
        na.setdefault("snippet_available", na.get("content") is not None)
        new_anchors.append(na)
    up["anchors"] = new_anchors

    created_at = up.pop("created_at", None) or _utc_now_iso()
    up["source"] = {
        "platform": "tokenpak-cli",
        "source_type": "file",
        "created_at": created_at,
        "source_hash": _aggregate_source_hash(new_anchors),
    }
    up.setdefault("status", PakStatus.PROPOSED.value)
    up.setdefault("authority", PakAuthority.FILE_SOURCE.value)
    up.setdefault("confidence", PakConfidence.HIGH.value)
    up.setdefault("retention", {"ttl": default_retention_for(subtype).value})
    up.setdefault("privacy", {"class": PakPrivacyClass.LOCAL_ONLY.value})
    up.setdefault(
        "relationships",
        {"depends_on": [], "supersedes": [], "related": [], "conflicts_with": []},
    )
    return up, True


def _compute_checksum(payload: dict[str, Any]) -> str:
    """Checksum over the Pak body: sha256 of the sorted-key JSON rendering,
    excluding the ``checksum`` and ``pak_id`` fields themselves.

    This construction is shared by ``create`` (stamping), ``import``
    (verification) and ``migrate`` (re-stamping) and is unchanged from the
    schema_version-1 writer — v1 files verify exactly as before.
    """
    import hashlib

    body = json.dumps(
        {k: v for k, v in payload.items() if k not in ("checksum", "pak_id")},
        sort_keys=True,
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(body).hexdigest()


def _derive_pak_id(checksum: str) -> str:
    """Derive the ``pak:<16-hex>`` id from a ``sha256:...`` checksum."""
    return "pak:" + checksum[len("sha256:") : len("sha256:") + 16]


def _aggregate_source_hash(anchors: list[dict[str, Any]]) -> str:
    """Deterministic sha256 over the anchor set (path + per-file hash pairs).

    Serves as the canonical ``source.source_hash`` for file-form Paks:
    stable across runs for identical directory content, independent of
    embedding choices (content vs reference-only anchors).
    """
    import hashlib

    h = hashlib.sha256()
    for a in sorted(anchors, key=lambda a: str(a.get("path", ""))):
        h.update(str(a.get("path", "")).encode("utf-8"))
        h.update(b"\x00")
        h.update(str(a.get("source_hash", "") or a.get("sha256", "")).encode("utf-8"))
        h.update(b"\x00")
    return h.hexdigest()


def _utc_now_iso() -> str:
    """UTC timestamp in the file-form's ``...Z`` second-resolution format."""
    import datetime

    return (
        datetime.datetime.now(datetime.timezone.utc)
        .replace(tzinfo=None)
        .isoformat(timespec="seconds")
        + "Z"
    )


def _estimate_tokens(anchors: list[dict[str, Any]]) -> int:
    """Rough token estimate (chars / 4) over embedded anchor content.

    Beta 1 placeholder — Pro adds real model-specific tokenizers.
    """
    total_chars = 0
    for a in anchors:
        c = a.get("content")
        if isinstance(c, str):
            total_chars += len(c)
    return total_chars // 4


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _read_pak_recall_enabled() -> bool:
    """Mirrors :func:`tokenpak.proxy.app_endpoints._read_pak_recall_enabled`.

    Inlined here (small surface, low risk of drift) rather than imported
    to avoid pulling the proxy module graph for `tokenpak pak status`.
    Lookup order: ``pro.pak_recall.enabled`` -> ``pak_recall.enabled`` ->
    legacy ``pro.multipak.enabled`` -> legacy ``multipak.enabled``.
    """
    try:
        from tokenpak.core.config_loader import load_config
    except ImportError:
        return False
    try:
        cfg = load_config()
    except Exception:
        return False
    if not isinstance(cfg, dict):
        return False
    pro = cfg.get("pro")
    if isinstance(pro, dict):
        for key in ("pak_recall", "multipak"):
            section = pro.get(key)
            if isinstance(section, dict):
                v = section.get("enabled")
                if isinstance(v, bool):
                    return v
    for key in ("pak_recall", "multipak"):
        section = cfg.get(key)
        if isinstance(section, dict):
            v = section.get("enabled")
            if isinstance(v, bool):
                return v
    return False


_read_multipak_enabled = _read_pak_recall_enabled


def _vault_block_count() -> int:
    """Best-effort vault index block count for `pak status`.

    Tester contract: ``pak status`` must NEVER trigger a heavy vault
    index load. The vault subsystem has its own ``tokenpak vault
    status`` verb for that. We only report a count when the proxy
    module is already loaded in this process AND the index is in
    memory; otherwise we return 0 with the understanding that the
    text/JSON output explains the user has to run ``tokenpak vault
    status`` for the real count.
    """
    import sys as _sys

    if "tokenpak.proxy.vault_bridge" not in _sys.modules:
        return 0
    try:
        from tokenpak.proxy.vault_bridge import get_vault_index

        vi = get_vault_index()
        if vi is None:
            return 0
        # Some implementations build the index lazily on call — only
        # consult an already-realised ``blocks`` mapping; never trigger
        # population from this status path.
        blocks = getattr(vi, "blocks", None)
        if not isinstance(blocks, dict):
            return 0
        return len(blocks)
    except Exception:
        return 0


def _promotion_candidate_count() -> int:
    """Count of journal entries marked as Pak promotion candidates."""
    from tokenpak import _paths

    db_path = _paths.under("companion", "journal.db")
    if not db_path.exists():
        return 0
    try:
        from tokenpak.companion.journal.pak_aware import count_promotion_candidates

        return count_promotion_candidates(db_path)
    except Exception:
        return 0


def _resolve_vault_pak(pak_ref: str) -> Pak | None:
    """Return a Pak instance for a vault: ID, or None when not indexed."""
    block_id = pak_ref[len("vault:") :]
    try:
        from tokenpak.proxy.vault_bridge import get_vault_index

        vi = get_vault_index()
        if vi is None:
            return None
        blocks = getattr(vi, "blocks", None) or {}
        block = blocks.get(block_id)
        if block is None:
            return None
        from tokenpak.vault.pak_adapter import vault_block_to_pak

        return vault_block_to_pak(block)
    except Exception:
        return None


def _inspect_vault_id(pak_ref: str, *, as_json: bool) -> int:
    pak = _resolve_vault_pak(pak_ref)
    if pak is None:
        msg = f"vault block not indexed: {pak_ref}"
        if as_json:
            print(json.dumps({"error": "pak_not_found", "detail": msg}))
        else:
            print(f"✗ tokenpak pak inspect — {msg}", file=sys.stderr)
        return 1
    payload = pak.to_dict()
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        _print_pak_text(payload)
    return 0


def _inspect_from_file(path: str, *, as_json: bool) -> int:
    p = Path(path)
    if not p.exists():
        msg = f"file not found: {path}"
        if as_json:
            print(json.dumps({"error": "file_not_found", "detail": msg}))
        else:
            print(f"✗ tokenpak pak inspect — {msg}", file=sys.stderr)
        return 1
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        msg = f"cannot parse Pak file: {exc}"
        if as_json:
            print(json.dumps({"error": "invalid_pak_file", "detail": msg}))
        else:
            print(f"✗ tokenpak pak inspect — {msg}", file=sys.stderr)
        return 1
    if as_json:
        print(json.dumps(data, indent=2))
    else:
        _print_pak_text(data)
    return 0


def _print_pak_text(payload: dict[str, Any]) -> None:
    """Render a Pak's metadata — one canonical view for every shape.

    File-form (schema_version 2) and adapter/wire-form payloads share the
    canonical field set, so a single renderer covers both; the file-form
    extension fields print only when present. Legacy schema_version-1
    payloads are normalized in memory first (the on-disk file is left
    untouched) and flagged with a ``pak migrate`` hint.
    """
    display, was_legacy = upgrade_pak_payload(payload)

    print(f"Pak {display.get('pak_id', '?')}")
    print("─" * 40)
    print(f"  type        : {display.get('pak_type', '?')}")
    print(f"  title       : {display.get('title', '')}")
    if display.get("status") is not None:
        print(f"  status      : {display.get('status')}")
    if display.get("authority") is not None:
        print(f"  authority   : {display.get('authority')}")
    if display.get("confidence") is not None:
        print(f"  confidence  : {display.get('confidence')}")
    src = display.get("source") or {}
    if isinstance(src, dict) and src:
        print(f"  source      : {src.get('platform', '?')} ({src.get('source_type', '?')})")
        src_hash = src.get("source_hash", "") or ""
        print(f"  source_hash : {src_hash[:16]}…" if src_hash else "  source_hash : ")
        print(f"  created_at  : {src.get('created_at', '?')}")
    scope = display.get("scope", {}) or {}
    if scope.get("project"):
        print(f"  project     : {scope['project']}")

    # File-form extension fields — present on created/migrated Pak files.
    if display.get("objective"):
        print(f"  objective   : {display['objective']}")
    if display.get("ttl_hint"):
        print(f"  ttl hint    : {display['ttl_hint']}")
    if display.get("export_ends_at"):
        print(f"  export until: {display['export_ends_at']}")
    if display.get("token_estimate") is not None:
        print(f"  tokens (est): {display['token_estimate']}")
    if display.get("schema_version") is not None:
        anchors = display.get("anchors") or []
        print(f"  anchors     : {len(anchors)}")
    if display.get("checksum"):
        print(f"  checksum    : {display['checksum'][:32]}…")
    if display.get("source_root"):
        print(f"  source_root : {display['source_root']}")

    if display.get("summary"):
        print()
        print("Summary:")
        print(f"  {display['summary']}")
    if display.get("continuation_notes"):
        print()
        print("Continuation notes:")
        print(f"  {display['continuation_notes']}")
    if was_legacy:
        print()
        print(
            "ℹ️  Legacy Pak schema shown in canonical form — upgrade the file "
            "with: tokenpak pak migrate <pak-file>"
        )


def _emit_pro_required(detail: str, *, as_json: bool) -> int:
    """Standardized "this needs the Pro daemon" error response.

    Exit code 1 (user-facing error). Mirrors the
    /pak/v1/* 501 envelope so machine consumers see one shape.
    """
    payload = {
        "error": "not_implemented",
        "reason": "pro_daemon_required",
        "detail": detail,
        "suggested_action": "Install TokenPak Pro (tokenpak-paid, not on PyPI) to enable this surface.",
    }
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"✗ tokenpak pak — {detail}", file=sys.stderr)
        print(
            "  Install TokenPak Pro (tokenpak-paid, not on PyPI) to enable this surface.",
            file=sys.stderr,
        )
    return 1


# ---------------------------------------------------------------------------
# PakRecall plan handlers (`tokenpak pak plan [preview|explain|report]`)
# ---------------------------------------------------------------------------


class PakSummary(TypedDict, total=False):
    """Normalized Pak fields rendered by ``tokenpak pak plan``."""

    pak_id: str
    title: str
    created_at: str
    reason_codes: list[str]
    risk_flags: list[str]
    scoring: str


DEFAULT_ADVISORY_FORBIDDEN_VOCAB: tuple[str, ...] = (
    "TODO-WIP",
    "DRAFT-DRAFT",
    "PLACEHOLDER",
)


def cmd_pak_plan_preview(args: Any) -> int:
    db = _recall_db()
    rows = _query_paks(db, limit=int(getattr(args, "limit", 10))) if db else []
    paks = [_pak_summary(r) for r in rows]

    report_payload: dict[str, object] = {
        "scope": "preview",
        "scoring": "not-shipped-in-OSS",
        "note": ("Beta 1 OSS preview is unscored. Pro Local adds the scorer + ranking pipeline."),
        "recall_db": str(db) if db else None,
        "pak_count": len(paks),
        "paks": paks,
    }
    if getattr(args, "as_json", False):
        print(json.dumps(report_payload, indent=2, sort_keys=True))
        return 0

    print("PakRecall plan preview (OSS, unscored)")
    print("──────────────────────────────────────")
    if not db or not db.exists():
        print(f"ℹ️  No recall db found at {db}")
        print(
            "   The foundation tables ship in Beta 1 OSS; the capture "
            "pipeline that populates them is Pro."
        )
        return 0
    if not paks:
        print(f"ℹ️  Recall db exists at {db} but contains no Paks yet.")
        return 0
    for p in paks:
        print(f"  • {p['pak_id']}  {p.get('title', '')[:40]}")
        if p.get("reason_codes"):
            print(f"      reasons: {', '.join(p['reason_codes'])}")
        if p.get("risk_flags"):
            print(f"      risks  : {', '.join(p['risk_flags'])}")
    print()
    print("Scoring is Pro — install TokenPak Pro (not on PyPI) for ranked previews.")
    return 0


def cmd_pak_plan_explain(args: Any) -> int:
    db = _recall_db()
    if not db or not db.exists():
        msg = "no recall db on disk"
        if getattr(args, "as_json", False):
            print(json.dumps({"error": "no_recall_db", "detail": msg}))
        else:
            print(f"✗ tokenpak pak plan explain — {msg}", file=sys.stderr)
        return 1
    row = _query_pak_by_id(db, args.pak_id)
    if not row:
        msg = f"pak not in recall db: {args.pak_id}"
        if getattr(args, "as_json", False):
            print(json.dumps({"error": "pak_not_found", "detail": msg}))
        else:
            print(f"✗ tokenpak pak plan explain — {msg}", file=sys.stderr)
        return 1
    summary = _pak_summary(row)
    summary["scoring"] = "not-shipped-in-OSS"
    if getattr(args, "as_json", False):
        print(json.dumps(summary, indent=2, sort_keys=True))
        return 0
    print(f"Pak {summary['pak_id']}")
    print("─" * 50)
    for k, v in summary.items():
        if k == "pak_id":
            continue
        print(f"  {k:20s}: {v}")
    return 0


def cmd_pak_plan_report(args: Any) -> int:
    db = _recall_db()
    if not db or not db.exists():
        empty_payload: dict[str, object] = {
            "recall_db": str(db) if db else None,
            "present": False,
            "pak_count": 0,
            "reason_code_counts": {},
            "risk_flag_counts": {},
            "advisory_vocab": {"checked": False, "note": "no Paks to lint"},
        }
        if getattr(args, "as_json", False):
            print(json.dumps(empty_payload, indent=2, sort_keys=True))
        else:
            print("PakRecall plan report")
            print("─────────────────────")
            print(f"ℹ️  No recall db at {db}")
            print("   Foundation tables ship in OSS; population is Pro.")
        return 0

    rows = _query_paks(db, limit=10_000)
    summaries = [_pak_summary(r) for r in rows]
    reason_counts: dict[str, int] = {}
    risk_counts: dict[str, int] = {}
    for s in summaries:
        for r in s.get("reason_codes", []) or []:
            reason_counts[r] = reason_counts.get(r, 0) + 1
        for r in s.get("risk_flags", []) or []:
            risk_counts[r] = risk_counts.get(r, 0) + 1

    matches = _advisory_vocab_matches(summaries)
    payload: dict[str, object] = {
        "recall_db": str(db),
        "present": True,
        "pak_count": len(summaries),
        "reason_code_counts": reason_counts,
        "risk_flag_counts": risk_counts,
        "advisory_vocab": {
            "checked": True,
            "matches": matches,
        },
    }
    if getattr(args, "as_json", False):
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0

    print("PakRecall plan report")
    print("─────────────────────")
    print(f"  recall db   : {db}")
    print(f"  pak count   : {len(summaries)}")
    if reason_counts:
        print("  reason codes:")
        for k, v in sorted(reason_counts.items(), key=lambda kv: -kv[1]):
            print(f"    {k:30s} {v}")
    if risk_counts:
        print("  risk flags  :")
        for k, v in sorted(risk_counts.items(), key=lambda kv: -kv[1]):
            print(f"    {k:30s} {v}")
    print(f"  advisory vocab matches: {len(matches)}")
    return 0


def _recall_db() -> Optional[Path]:
    """Resolve the recall db path under the canonical TokenPak home."""
    from tokenpak import _paths

    return _paths.under("companion", "recall.db")


def _query_paks(db: Path, *, limit: int) -> list[dict[str, object]]:
    """Return up to ``limit`` Pak rows joined with their reasons + risks.

    Reason/risk metadata lives in the recall store's ``pak_reason_codes``
    and ``pak_risk_flags`` tables.
    """
    if not db.exists():
        return []
    from tokenpak.telemetry._sqlite_uri import connect_readonly

    try:
        conn = connect_readonly(db)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return []
    try:
        tables = {
            r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        pak_table = "paks" if "paks" in tables else "pak" if "pak" in tables else None
        if pak_table is None:
            return []
        rows = list(
            conn.execute(f"SELECT * FROM {pak_table} ORDER BY rowid DESC LIMIT ?", (limit,))
        )
        out: list[dict[str, object]] = []
        for r in rows:
            d = cast(dict[str, object], dict(r))
            pak_id_value = d.get("pak_id")
            pak_id = str(pak_id_value) if pak_id_value is not None else None
            d["_reason_codes"] = _join_codes(conn, "pak_reason_codes", pak_id)
            d["_risk_flags"] = _join_codes(conn, "pak_risk_flags", pak_id)
            out.append(d)
        return out
    finally:
        conn.close()


def _query_pak_by_id(db: Path, pak_id: str) -> Optional[dict[str, object]]:
    rows = _query_paks(db, limit=10_000)
    for r in rows:
        if r.get("pak_id") == pak_id:
            return r
    return None


def _join_codes(conn: sqlite3.Connection, table: str, pak_id: Optional[str]) -> list[str]:
    if not pak_id:
        return []
    try:
        rows = list(conn.execute(f"SELECT * FROM {table} WHERE pak_id = ?", (pak_id,)))
    except sqlite3.Error:
        return []
    out: list[str] = []
    for r in rows:
        d = dict(r)
        for k in ("code", "reason_code", "flag", "risk_flag"):
            if k in d and d[k]:
                out.append(str(d[k]))
                break
    return out


def _text_field(row: dict[str, object], *keys: str, default: str = "") -> str:
    for key in keys:
        value = row.get(key)
        if value is not None:
            return str(value)
    return default


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value]


def _pak_summary(row: dict[str, object]) -> PakSummary:
    return PakSummary(
        pak_id=_text_field(row, "pak_id", "id", default="?"),
        title=_text_field(row, "title", "name"),
        created_at=_text_field(row, "created_at", "ts"),
        reason_codes=_string_list(row.get("_reason_codes", [])),
        risk_flags=_string_list(row.get("_risk_flags", [])),
    )


def _advisory_vocab_matches(summaries: list[PakSummary]) -> list[dict[str, str]]:
    """Apply the advisory-vocab lint to Pak titles/identifiers."""
    forbidden = list(DEFAULT_ADVISORY_FORBIDDEN_VOCAB)
    if not forbidden:
        return []
    out: list[dict[str, str]] = []
    for s in summaries:
        text = " ".join(str(s.get(k, "")) for k in ("title", "pak_id"))
        for term in forbidden:
            if term in text:
                out.append({"pak_id": s["pak_id"], "term": term})
    return out


__all__ = [
    "PakSummary",
    "build_pak_parser",
    "cmd_pak_create",
    "cmd_pak_export",
    "cmd_pak_import",
    "cmd_pak_inspect",
    "cmd_pak_migrate",
    "cmd_pak_plan_explain",
    "cmd_pak_plan_preview",
    "cmd_pak_plan_report",
    "cmd_pak_status",
    "upgrade_pak_payload",
]
