# TokenPak Protocol Specification v1.0 — The Context Standard

> **Status:** Stable · **Version:** 1.0 · **Schema:** `https://tokenpak.dev/schema/v1.0.json`

---

## Overview

TokenPak is an open, vendor-neutral context packaging format that lets any AI system — agents, LLM pipelines, RAG systems, MCP servers — create and exchange structured context packs. Two completely different systems can exchange TokenPaks without requiring the TokenPak proxy.

**Design goals:**
- Interoperability: LangChain generates a pack → CrewAI reads it, no glue code
- Compactness: Budget-aware, compaction policies built in
- Traceability: Full provenance and chain of custody
- Extensibility: MCP/skills support, optional embeddings, cryptographic signatures

---

## Pack Structure

```
TokenPak
 │
 ├─ header (required) Version, ID, timestamp, schema
 ├─ metadata (required) Task, source, target, tags, TTL
 ├─ blocks[] (required) Content: knowledge, code, instructions...
 ├─ capabilities (optional) Tools, skills, MCP servers, resources
 ├─ constraints (optional) Model reqs, permissions, guardrails
 ├─ state (optional) Workflow tracking, checkpoints
 ├─ provenance (optional) Origin, transforms, trust, signatures
 ├─ policies (optional) Compaction modes, token budgets
 └─ embeddings (optional) Block vectors for semantic search
```

---

## Section 1: Header (Required)

Uniquely identifies the pack and its schema version.

```json
{
 "header": {
 "version": "1.0",
 "id": "pak_a1b2c3d4e5f6",
 "created": "2026-03-07T08:30:00Z",
 "schema": "https://tokenpak.dev/schema/v1.0.json"
 }
}
```

| Field | Type | Required | Description |
|----------|--------|----------|--------------------------------------|
| version | string | ✅ | Protocol version. A v1.0 writer always emits `"1.0"`. |
| id | string | ✅ | Unique pack ID. Prefix `pak_` + hex. |
| created | string | ✅ | ISO 8601 creation timestamp with a UTC offset (`Z`). |
| schema | string | ❌ | JSON Schema URL for validation. |

---

## Section 2: Metadata (Required)

Describes what the pack is for and who it's between.

```json
{
 "metadata": {
 "task": "debug_proxy_issue",
 "source": "agent:research_agent",
 "target": "agent:coding_agent",
 "tags": ["debugging", "proxy", "urgent"],
 "expires": "2026-03-08T08:30:00Z"
 }
}
```

| Field | Type | Required | Description |
|---------|----------------|----------|---------------------------------------------------|
| task | string | ✅ | Human-readable task description. |
| source | string | ✅ | Creator identifier. Format: `agent:id`, `user:id`.|
| target | string | ❌ | Intended recipient. Same format as `source`. |
| tags | array[string] | ❌ | Searchable labels. |
| expires | string | ❌ | ISO 8601 TTL with a UTC offset (`Z`). Recipients should reject stale packs.|

---

## Section 3: Blocks (Required, min 1)

The primary content of the pack. Each block has a `type`, `id`, and `content`.

### Block Types

| Type | Purpose | Priority Default | Compaction |
|--------------|-----------------------------------|------------------|--------------------|
| instructions | System prompts, rules | critical | Never compress |
| code | Source code, configs | high | Treesitter-aware |
| knowledge | Documentation, facts | high | Semantic OK |
| memory | Agent state, preferences | medium | Capsule compress |
| conversation | Chat history, turns | medium | Older turns OK |
| evidence | Retrieved documents, citations | low | Aggressive OK |
| system | Internal routing (not sent to LLM)| internal | Not sent to model |

### Block Schema

```json
{
 "blocks": [
 {
 "type": "instructions",
 "id": "system_prompt",
 "content": "You are a debugging assistant...",
 "tokens": 150,
 "priority": "critical",
 "compacted": false
 },
 {
 "type": "knowledge",
 "id": "api_docs",
 "content": "API documentation...",
 "tokens": 420,
 "priority": "high",
 "quality": 0.92,
 "compacted": false
 },
 {
 "type": "evidence",
 "id": "retrieved_doc_001",
 "content": "Search result content...",
 "tokens": 310,
 "priority": "medium",
 "quality": 0.85,
 "compacted": true,
 "provenance": {
 "source_type": "pinecone",
 "source_id": "doc_abc123",
 "retrieved_at": "2026-03-07T08:25:00Z"
 }
 }
 ]
}
```

### Block Fields

| Field | Type | Required | Description |
|------------|--------|----------|----------------------------------------------------|
| type | string | ✅ | One of the block types above. |
| id | string | ✅ | Unique within this pack. Alphanumeric + `_-`. |
| content | string | ✅ | Text content of the block. |
| tokens | int | ❌ | Estimated token count. Computed if omitted. |
| priority | string | ❌ | `critical`, `high`, `medium`, `low`, `internal`. |
| quality | float | ❌ | 0.0–1.0 relevance score. Used for compaction order.|
| compacted | bool | ❌ | Whether content has been compressed. |
| provenance | object | ❌ | Source tracking for evidence blocks. |

### Priority Values

| Value | Description |
|----------|-----------------------------------------|
| critical | Never drop. Instructions, active system.|
| high | Drop last. Core task context. |
| medium | Drop if over budget. |
| low | Drop first. Background context. |
| internal | Routing metadata. Not forwarded to LLM. |

---

## Section 4: Capabilities (Optional)

Declares what the receiving agent can do — tools, MCP skills, servers, and resources.

```json
{
 "capabilities": {
 "tools": [
 {
 "name": "read_file",
 "description": "Read contents of a file",
 "parameters": {
 "type": "object",
 "properties": {
 "path": {"type": "string", "description": "File path to read"}
 },
 "required": ["path"]
 },
 "provider": "mcp:filesystem"
 }
 ],
 "skills": [
 {
 "id": "code_review",
 "name": "Code Review Skill",
 "description": "Review PRs and suggest improvements",
 "mcp_server": "mcp://localhost:3001/github"
 }
 ],
 "mcp_servers": [
 {
 "uri": "mcp://localhost:3000/filesystem",
 "name": "filesystem",
 "capabilities": ["read", "write", "list"],
 "authenticated": true
 },
 {
 "uri": "mcp://localhost:3001/github",
 "name": "github",
 "capabilities": ["issues", "prs", "repos"]
 }
 ],
 "resources": [
 {
 "uri": "mcp://filesystem/home/user/project",
 "name": "Project Directory",
 "mime_type": "inode/directory",
 "readable": true,
 "writable": false
 }
 ]
 }
}
```

---

## Section 5: Constraints (Optional)

Specifies model requirements, runtime permissions, and safety guardrails.

```json
{
 "constraints": {
 "model": {
 "min_context_window": 100000,
 "requires_vision": false,
 "requires_tools": true,
 "preferred_models": ["claude-3-opus", "gpt-4-turbo"]
 },
 "permissions": {
 "can_execute_code": true,
 "can_access_network": true,
 "can_modify_files": false,
 "can_send_messages": false,
 "allowed_domains": ["github.com", "api.anthropic.com"]
 },
 "guardrails": {
 "max_cost_usd": 5.00,
 "timeout_seconds": 300,
 "max_tokens_output": 4096,
 "require_human_approval": ["file_delete", "send_email"]
 }
 }
}
```

---

## Section 6: State (Optional)

Tracks position in a multi-step workflow for resumable pipelines.

```json
{
 "state": {
 "workflow_id": "wf_research_to_write_001",
 "step_index": 2,
 "total_steps": 4,
 "checkpoints": [
 {"step": 1, "pack_id": "pak_step1_abc", "timestamp": "2026-03-07T08:00:00Z"},
 {"step": 2, "pack_id": "pak_step2_def", "timestamp": "2026-03-07T08:15:00Z"}
 ],
 "parent_pack_id": "pak_original_request",
 "resumable": true,
 "status": "in_progress"
 }
}
```

| Field | Type | Description |
|----------------|---------------|----------------------------------------------|
| workflow_id | string | Identifier for the overall workflow. |
| step_index | int | Current step (0-indexed). |
| total_steps | int | Total steps if known. |
| checkpoints | array | History of prior steps with their pack IDs. |
| parent_pack_id | string | Pack that originated this workflow. |
| resumable | bool | Whether execution can be resumed mid-step. |
| status | string | `not_started`, `in_progress`, `done`, `failed`|

---

## Section 7: Provenance (Optional)

Full lineage tracking: where did this pack come from, what was done to it, how trusted is it?

```json
{
 "provenance": {
 "source_packs": ["pak_research_001", "pak_retrieval_002"],
 "transforms": [
 {"type": "merge", "timestamp": "2026-03-07T08:20:00Z", "agent": "orchestrator"},
 {"type": "compact", "mode": "balanced", "timestamp": "2026-03-07T08:21:00Z", "agent": "orchestrator"}
 ],
 "trust_level": "verified",
 "signatures": [
 {
 "signer": "agent:orchestrator",
 "algorithm": "ed25519",
 "signature": "base64encodedvalue...",
 "timestamp": "2026-03-07T08:22:00Z"
 }
 ]
 }
}
```

### Trust Levels

| Level | Description |
|------------|--------------------------------------------------|
| verified | Content signed and verifiable. |
| unverified | Content not signed; treat with caution. |
| generated | Content was AI-generated; may contain errors. |

`trust_level` and `signatures` are statements by the sender. `tokenpak validate` checks their form only and does not verify a signature.

### Transform Types

| Type | Description |
|----------|-------------------------------------|
| merge | Multiple packs combined. |
| compact | Content reduced by compaction mode. |
| filter | Blocks removed by policy. |
| enrich | Blocks added (e.g., RAG retrieval). |
| sign | Cryptographic signature applied. |

---

## Section 8: Policies (Optional)

Controls how the pack is compacted when it exceeds token budgets.

```json
{
 "policies": {
 "compaction": {
 "mode": "balanced",
 "max_tokens": 8000,
 "priority_order": ["instructions", "code", "knowledge", "memory", "conversation"],
 "per_type_limits": {
 "evidence": {"max_tokens": 1500, "mode": "aggressive"},
 "conversation": {"max_tokens": 1000, "hot_window": 3}
 }
 },
 "budget": {
 "total": 8000,
 "per_block_max": 2000,
 "reserve_for_output": 2000
 }
 }
}
```

### Compaction Modes

| Mode | Description | Relative reduction | Deterministic |
|------------|------------------------------------|-----------|---------------|
| lossless | Whitespace/formatting only | Minimal | ✅ |
| balanced | Smart compression, preserves facts | Moderate | ✅ |
| aggressive | Maximum token reduction | High | ✅ |
| semantic | Embedding-guided summarization | Maximum | ❌ |

---

## Section 9: Embeddings (Optional)

Pre-computed embedding vectors for semantic search and similarity-based compaction.

```json
{
 "embeddings": {
 "model": "text-embedding-3-small",
 "dimensions": 1536,
 "block_vectors": {
 "system_prompt": [0.023, -0.041, 0.087],
 "retrieved_doc_001": [0.087, 0.012, -0.033]
 }
 }
}
```

---

## Wire Format

A block document travels as JSON: UTF-8 without a byte order mark, with one object at the root. JSON is the form that the schema, `tokenpak validate` and the packages in this repository use.

### Text Form (informational)

A compact text form is described here for reference. TokenPak ships no reader or writer for it in v1.0, and `tokenpak validate` does not accept it.

```
TOKENPAK/1.0
ID: pak_a1b2c3d4e5f6
BUDGET: 8000/1230
MODE: balanced
CAPABILITIES: 3 tools, 1 skill, 2 mcp_servers
TRUST: verified

[instructions:system_prompt] priority=critical tokens=150
You are a debugging assistant...

[knowledge:api_docs] priority=high tokens=420 quality=0.92
API documentation content...

[evidence:search_001] priority=medium tokens=310 compacted
Compressed search results...

---CAPABILITIES---
@tool read_file provider=mcp:filesystem
@tool write_file provider=mcp:filesystem
@skill code_review server=mcp://localhost:3001/github

---END---
```

### Text Form Rules

1. First line: always `TOKENPAK/1.0`
2. Header fields: `KEY: VALUE` lines before first block
3. Block markers: `[type:id]` with optional `key=value` attributes
4. Block content: lines immediately following the marker
5. Capabilities section: after `---CAPABILITIES---`
6. Pack ends with `---END---`

---

## Versioning & Backward Compatibility

### Current Version: 1.0

- Implementations MUST reject packs with unknown major versions.
- Implementations SHOULD warn on packs with unknown minor versions.
- Unknown fields in optional sections MUST be ignored by a receiver (forward compatibility).
- Required fields (`header`, `metadata`, `blocks`) MUST be present.

### Roles

The schema is the contract for a writer. A receiver accepts more, so that it can read a later 1.x pack.

| Input | Writer (`strict`) | Receiver (`receiver`) | Annotated packs (`compat`) |
|---|---|---|---|
| `header.version` other than `1.0`, major version 1 | Error | Warning | Warning |
| Another major version, or a malformed version | Error | Error | Error |
| Undeclared key at the root | Error | Ignored with a warning | Error |
| Root `_comment` | Error | Ignored with a warning | Ignored with a warning if it is a string, otherwise an error |
| Undeclared key inside a section or a block | Error | Ignored with a warning | Ignored with a warning |
| Unknown block type | Error | Block skipped with a warning | Block skipped with a warning |
| Unknown transform type, or a repeated tag | Error | Warning | Warning |
| Repeated key in one object | Error | Warning; the last value is used | Warning; the last value is used |
| Value that is not an absolute URI in `header.schema` or a block's `provenance.url` | Error | Warning | Warning |
| `NaN` or an infinite number under an undeclared key or in data that accepts any key | Error | Warning | Warning |
| Missing required field, or another wrong value in a declared field | Error | Error | Error |
| `metadata.expires` in the past | Warning | Warning | Warning |

`policies.compaction.per_type_limits.<type>`, the `parameters` of a tool and the `parameters_schema` of a skill accept any key in every role.

A receiver MUST reject the pack, and not continue with less content, when:

1. Every block has an unknown type, so no usable block is left. A receiver that builds a model prompt does not count `system` and `internal` blocks as usable.
2. A block with an unknown type has the priority `critical`.
3. It verifies a signature over the pack and the check fails. It verifies the bytes as received, before it ignores or removes anything.
4. It passes the pack on and cannot keep every section, unknown field and skipped block unchanged.

`tokenpak validate` applies rule 1 for unknown types, and rule 2. It does not build prompts, verify signatures or pass packs on, so the rest of rule 1 and rules 3 and 4 are for the receiving program.

An ignored field or skipped block has no effect. It never grants a permission, raises a budget or runs code.

### Version Negotiation

When exchanging packs between systems:
1. Sender MUST include `header.version`.
2. Receiver checks major version. If unsupported → reject with error.
3. Receiver ignores unknown fields and skips unknown block types, within the limits in [Roles](#roles).

### Future Versions

| Change Type | Version Bump | Notes |
|---------------------|-------------|----------------------------------|
| New optional field | Minor (1.x) | Backward compatible |
| New required field | Major (x.0) | Breaking change, needs migration |
| New block type | Minor (1.x) | Receivers skip unknown types |
| Removed field | Major (x.0) | Breaking change |

### Migration Guide (v1.x → v2.0, future)

Future migration guides will be published at `https://tokenpak.dev/migration/v2.0` and included in `docs/MIGRATION_GUIDE.md`.

---

## Full JSON Example

See `examples/full.tokenpak.json` for a complete pack using all sections.
See `examples/minimal.tokenpak.json` for the minimum valid pack.

The example packs pass the `strict` profile. They have no `expires`, so they stay valid.

---

## Validation

```bash
# Validate a pack file
tokenpak validate my_pack.json

# Validate with verbose output
tokenpak validate my_pack.json --verbose

# Validate and output JSON result
tokenpak validate my_pack.json --json

# Check a pack that you write, or a 1.x pack that you read
tokenpak validate my_pack.json --profile strict
tokenpak validate my_pack.json --profile receiver
```

The command checks JSON block documents: `header`, `metadata`, `blocks` and the optional sections above. Pak files (`tokenpak pak`), signed handoffs, capability lists (`tokenpak protocol validate`) and configuration files (`tokenpak config-check`) are other formats.

Without `--profile`, the command runs the basic checks of earlier releases. They ignore undeclared keys without a message, report an unknown block type as an error, and do not check every declared field. A profile adds the full v1.0 schema and the rules of one [role](#roles). In a profile:

- Every timestamp must be an RFC 3339 timestamp with a UTC offset. A leap second (`23:59:60`) is not accepted.
- `true` and `false` are not numbers, and `2.0` is an integer.
- A number in a declared field must be finite.
- The program reads the schema file of the installed package, so TokenPak must be installed as files. A profile does not work when Python imports TokenPak from a zip file or directly from a wheel.

| Exit code | Meaning |
|---|---|
| 0 | Valid. There can be warnings. |
| 1 | Not valid, the file cannot be read as JSON, or the schema in the package cannot be read. |
| 2 | Wrong command usage. |

---

## Interoperability Reference

### Interop Checklist

A pack is interoperable when:
- [ ] `header.version` is present and parseable
- [ ] `metadata.task` and `metadata.source` are non-empty
- [ ] At least one block with `type`, `id`, and `content`
- [ ] No required fields missing
- [ ] Expires not in the past (if set)

### Success Scenario

> A LangChain developer creates a TokenPak with MCP skills.
> A CrewAI developer receives it and can use those skills.
> Neither needs the TokenPak proxy.
> The pack validates against the schema.
> Provenance shows the chain of custody.

---

*TokenPak Protocol Specification v1.0 — Published 2026-03-07*
