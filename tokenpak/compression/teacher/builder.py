from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from datetime import timezone as _timezone
from itertools import islice
from pathlib import Path
from typing import Any
from urllib.parse import unquote

UTC = _timezone.utc

FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n", re.DOTALL)
TAG_LINE_RE = re.compile(r"^tags:\s*\[(.*?)\]\s*$", re.MULTILINE)
MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
MD_TITLE_RE = re.compile(r"""\s+(?:"[^"]*"|'[^']*')$""")
WIKI_LINK_RE = re.compile(r"\[\[([^\]]+)\]\]")
DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")
URI_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


@dataclass
class TeacherPackResult:
    version: str
    source_fingerprint: str
    recipe_count: int
    output_dir: Path
    recipes_path: Path
    validation_path: Path
    # The summary this build wrote. Another build into the same output
    # directory can replace the report file before a caller reads it.
    validation_summary: dict[str, int] = field(default_factory=dict)


class TeacherPackBuilder:
    def __init__(
        self,
        source_roots: list[Path],
        command_roots: list[Path],
        output_root: Path,
        version: str = "v1",
        default_budget: int = 1600,
    ) -> None:
        self.source_roots = source_roots
        self.command_roots = command_roots
        self.output_root = output_root
        self.version = version
        self.default_budget = default_budget

    def build(self) -> TeacherPackResult:
        markdown_files = self._discover_markdown_files()
        command_intents = self._discover_command_intents()
        source_digest = self._source_fingerprint(markdown_files, command_intents)

        recipes: list[dict[str, Any]] = []
        for intent in sorted(command_intents):
            key = intent.lower()
            matches = (
                item for item in markdown_files if key in item["text"] or key in item["tags"]
            )
            matched_sources = list(islice(matches, 5))
            required = [m["path"] for m in matched_sources[:2]]
            optional = [m["path"] for m in matched_sources[2:5]]
            estimated_tokens = sum(m["estimated_tokens"] for m in matched_sources)
            recipes.append(
                {
                    "intent": intent,
                    "required_blocks": required,
                    "optional_blocks": optional,
                    "token_budget": {
                        "target": self.default_budget,
                        "estimated": estimated_tokens,
                        "status": "warning" if estimated_tokens > self.default_budget else "ok",
                    },
                }
            )

        validation = self._validate(recipes, markdown_files)

        output_dir = self.output_root / self.version
        output_dir.mkdir(parents=True, exist_ok=True)
        recipes_path = output_dir / "intent_recipes.json"
        validation_path = output_dir / "validation_report.json"

        recipes_doc = {
            "version": self.version,
            "generated_at": datetime.now(UTC).isoformat(),
            "source_fingerprint": source_digest,
            "recipes": recipes,
        }
        recipes_path.write_text(
            json.dumps(recipes_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        validation_path.write_text(
            json.dumps(
                {"version": self.version, "source_fingerprint": source_digest, **validation},
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )

        return TeacherPackResult(
            version=self.version,
            source_fingerprint=source_digest,
            recipe_count=len(recipes),
            output_dir=output_dir,
            recipes_path=recipes_path,
            validation_path=validation_path,
            validation_summary=dict(validation["summary"]),
        )

    def _discover_markdown_files(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        seen: set[Path] = set()
        for root in self.source_roots:
            if not root.exists():
                continue
            for path in sorted(root.rglob("*.md")):
                # Roots such as ``vault`` and ``vault/../vault`` name the same
                # files. Keep the path from the first root that supplied it.
                try:
                    identity = path.resolve()
                except (OSError, RuntimeError):
                    identity = path.absolute()
                if identity in seen:
                    continue
                try:
                    text = path.read_text(encoding="utf-8-sig")
                except (OSError, UnicodeError):
                    continue
                seen.add(identity)
                tags = sorted({t.strip().lower() for t in self._extract_tags(text) if t.strip()})
                links = sorted(set(self._extract_links(text)))
                estimated_tokens = max(1, int(len(text.split()) * 1.33))
                rows.append(
                    {
                        "path": str(path),
                        "text": text.lower(),
                        "digest": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                        "tags": tags,
                        "links": links,
                        "estimated_tokens": estimated_tokens,
                    }
                )
        return rows

    def _discover_command_intents(self) -> list[str]:
        intents: set[str] = set()
        for root in self.command_roots:
            if not root.exists():
                continue
            for py in sorted(root.glob("*.py")):
                if py.name.startswith("__") or not py.is_file():
                    continue
                intents.add(py.stem.replace("_", "-"))
        return sorted(intents)

    def _source_fingerprint(self, markdown_files: list[dict[str, Any]], intents: list[str]) -> str:
        h = hashlib.sha256()
        # Recipe selection uses root order. Include the original note text
        # in the digest so equal-length edits can invalidate a stale match.
        for item in markdown_files:
            h.update(json.dumps([item["path"], item["digest"]]).encode("utf-8"))
        h.update(json.dumps(intents).encode("utf-8"))
        return h.hexdigest()[:16]

    def _extract_tags(self, text: str) -> list[str]:
        tags: list[str] = []
        fm = FRONTMATTER_RE.search(text)
        if fm:
            tag_line = TAG_LINE_RE.search(fm.group(1))
            if tag_line:
                tags.extend([t.strip().strip("\"'") for t in tag_line.group(1).split(",")])
        for line in text.splitlines():
            for token in line.split():
                if token.startswith("#") and len(token) > 1 and token[1:].isalnum():
                    tags.append(token[1:])
        return tags

    def _extract_links(self, text: str) -> list[tuple[str, bool]]:
        """Local link targets as ``(path, is_wiki_link)`` pairs."""
        links = []
        for pattern in (MD_LINK_RE, WIKI_LINK_RE):
            wiki = pattern is WIKI_LINK_RE
            for match in pattern.finditer(text):
                raw = match.group(1).strip()
                if wiki:
                    raw = raw.partition("|")[0]
                else:
                    raw = MD_TITLE_RE.sub("", raw).strip("<>")
                target = raw.partition("#")[0].partition("?")[0].strip()
                if not target or target.startswith(("//", "\\\\", "http://", "https://")):
                    continue
                # Detect a scheme before decoding, so ``Design%3A%20API.md`` stays
                # a local file. ``C:/notes/a.md`` is a local file, not scheme ``C``.
                if not wiki and not DRIVE_PATH_RE.match(target) and URI_SCHEME_RE.match(target):
                    continue
                links.append((target if wiki else unquote(target), wiki))
        return links

    def _validate(
        self, recipes: list[dict[str, Any]], markdown_files: list[dict[str, Any]]
    ) -> dict[str, Any]:
        known_paths = {m["path"] for m in markdown_files}
        missing_sources: list[str] = []
        stale_refs: list[dict[str, str]] = []
        token_budget_warnings: list[dict[str, Any]] = []

        for recipe in recipes:
            if not recipe["required_blocks"]:
                missing_sources.append(recipe["intent"])
            for ref in recipe["required_blocks"] + recipe["optional_blocks"]:
                if ref not in known_paths:
                    stale_refs.append({"intent": recipe["intent"], "ref": ref})
            budget = recipe["token_budget"]
            if budget["estimated"] > budget["target"]:
                token_budget_warnings.append(
                    {
                        "intent": recipe["intent"],
                        "estimated": budget["estimated"],
                        "target": budget["target"],
                    }
                )

        # Also detect markdown links that point to missing local files
        for source in markdown_files:
            base = Path(source["path"]).parent
            for link, wiki in source["links"]:
                shown = link
                if wiki and not link.lower().endswith(".md"):
                    # ``[[Release 1.2]]`` and ``[[LICENSE]]`` may name the
                    # exact file. Otherwise the target is the note of that name.
                    shown = link + ".md"
                    if _resolves(base / link, file_only=True):
                        continue
                if _resolves(base / shown, file_only=wiki):
                    continue
                stale_refs.append({"intent": "source-link", "ref": f"{source['path']} -> {shown}"})

        return {
            "summary": {
                "missing_source_count": len(missing_sources),
                "stale_ref_count": len(stale_refs),
                "token_budget_warning_count": len(token_budget_warnings),
            },
            "missing_sources": sorted(set(missing_sources)),
            "stale_refs": stale_refs,
            "token_budget_warnings": token_budget_warnings,
        }


def _resolves(target: Path, *, file_only: bool) -> bool:
    try:
        return target.is_file() if file_only else target.exists()
    except (OSError, ValueError):
        return False


def build_teacher_pack(
    source_roots: list[str],
    command_roots: list[str],
    output_root: str,
    version: str = "v1",
    default_budget: int = 1600,
) -> TeacherPackResult:
    builder = TeacherPackBuilder(
        source_roots=[Path(p).expanduser() for p in source_roots],
        command_roots=[Path(p).expanduser() for p in command_roots],
        output_root=Path(output_root).expanduser(),
        version=version,
        default_budget=default_budget,
    )
    return builder.build()
