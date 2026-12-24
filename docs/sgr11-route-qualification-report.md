---
title: SGR-11 route qualification report for TokenPakGuard token projections
rung: 2
audience: TokenPak engineering and QA reviewers
updated: 2026-12-24
status: current
---

# SGR-11 route qualification report

This report summarizes the offline shadow evaluation (SGR-10), route-level
qualification evidence (SGR-11), and unknown-document separation verification
(TRU-06) for TokenPakGuard input projections.

**Live admission status:** No live default admission decision, threshold,
context window, or wire byte was changed. All six routes **retain the
baseline estimator** until held-out completed provider usage pairs and
context-rejection measurements are collected on live traffic.

---

## 1. Root cause findings

### 1.1 Why the earlier shadow candidate (`555dda12`) missed 6 hard limits

The prior offline candidate replaced `max(standalone, projection)` with
`prior_count + suffix_est`, where `suffix_est` estimated the newly appended
128-character turn using the optimistic 4-characters-per-token heuristic
(`128 // 4 = 32` tokens, or `33` on Google). On the synthetic `dense`
boundary fixtures (`true_suffix = 64` tokens at 2 chars/token), the candidate
under-projected by 32 tokens (31 on Google):

- `anthropic_messages`: `dense_hard_+0` (`199,968` vs `200,000`), `dense_hard_+1` (`199,969` vs `200,001`) -> `hard -> soft` (2 misses)
- `openai_chat`: `dense_hard_+0` (`127,968` vs `128,000`), `dense_hard_+1` (`127,969` vs `128,001`) -> `hard -> soft` (2 misses)
- `google_generate`: `dense_hard_+0` (`999,969` vs `1,000,000`), `dense_hard_+1` (`999,970` vs `1,000,001`) -> `hard -> soft` (2 misses)

Baseline caught all 6 only because its prefix over-estimate (`+80` tokens)
masked the `-32` token suffix under-estimate (`+48` net). Removing the prefix
over-estimate without conservatively bounding the new suffix converted 6 hard
stops into soft holds despite lowering MAE (`32 < 48`).

### 1.2 Why the 6 live Codex Responses holds over-projected 2.1x–2.3x

On 1.37.0 (21–23 December 2026), six Codex Responses requests (`gpt-5.3-codex`,
unknown published context window -> fallback soft hold at `500,000`
`input + output`, i.e., `>= 495,904` input with default `4,096` output budget)
projected `496,136`–`500,846` input tokens after prior completed requests of
`219,490`–`237,550` tokens (`2.09x`–`2.27x`). Two mechanisms combined:

1. `estimator._content_tokens()` counts `reasoning.encrypted_content`
   ciphertext blobs (`966,352`–`1,116,200` characters) at 4 characters/token,
   adding `241,588`–`279,050` phantom tokens to `standalone`.
2. `estimator.estimate()` computes `max(standalone, prior_count + suffix_est)`.
   Even for observation 1, where the proxy already held the prior provider
   count (`233,006`), `standalone` (`497,358`) dominated `projection`
   (`233,041`) and triggered a false soft hold.

In addition, the earlier shadow candidate unconditionally skipped routes with
`window = None` (`codex_responses` and `astra_responses`).

---

## 2. Safety-first shadow projection candidate

Implemented in `tokenpak/proxy/tokenpak_guard/shadow_projection.py` (internal
shadow helper; `__all__ = []`; zero public API or live-path changes) and
replayed offline by `scripts/eval/guard_projection.py`:

- **Disjoint component decomposition:** Every standalone projection decomposes
  additively into `visible_and_structure + opaque + tools + tool_history + files + allowance == standalone`,
  alongside `estimated_cached` and `output_allowance`.
- **Byte-exact prefix verification:** Anchoring activates ONLY when route,
  model, complete prior provider usage, warm cache (`cached_tokens > 0`),
  `prefix_continuity == "verified"`, and canonical serialized prefix bytes
  (preserving tool order, key order, system/instructions, and prior opaque
  items) match verbatim.
- **Unchanged prefix opaque anchoring:** When the verified prefix contains
  opaque reasoning items (`encrypted_content` or `redacted_thinking`), those
  already-counted items anchor to `prior_count` instead of being recounted at
  4 chars/token.
- **Conservative new-suffix upper bound:** Every newly appended visible suffix
  is bounded by its full UTF-8 byte length plus turn framing overhead (at most
  1 token per UTF-8 byte under byte-level BPE and SentencePiece tokenizers).
  Low-density ASCII prose caps against baseline; punctuation/digit-dense and
  multi-byte non-ASCII (CJK) suffixes stay unclamped so dense suffixes cannot
  inherit baseline under-estimates.
- **Strict conservative fallbacks:** Any new opaque item in the suffix stays
  conservatively counted at 4 chars/token (`paired_with_new_opaque`, or full
  baseline fallback when no unchanged prefix opaque items exist). Rewritten
  prefixes, compaction, model/route changes, expired/unknown caches, stored
  history (`previous_response_id` / `conversation` / `item_reference`),
  unknown-size files, missing/partial/conflicting usage, and `unknown` prefix
  continuity always retain exact baseline.
- **No guessed windows:** `codex_responses` and `astra_responses` keep
  `window = None` and fallback `(500,000, 1,000,000)` `input + output`
  thresholds.

---

## 3. Offline evaluation results (220 cases)

Reproduced offline via `python -m scripts.eval.guard_projection --output <path>`
(network sockets blocked via audit hook):

- **Total cases:** 220 (`public_fixture`: 4, `sgr03_stub`: 2, `file`: 4,
  `control`: 58, `boundary`: 60, `adversarial_boundary`: 30,
  `opaque_boundary`: 50, `opaque_control`: 6, `codex_observation`: 6).
- **Newly missed hard limits:** **0 / 220** (all 6 previous misses resolved).

### 3.1 Synthetic plain-text and adversarial boundaries (90 cases)

| Route | Fixture group | n | Baseline MAE | Prior shadow (`555dda12`) | Candidate shadow MAE | Baseline hard misses | Candidate new hard misses |
| --- | --- | ---: | ---: | --- | ---: | ---: | ---: |
| `anthropic_messages` | `boundary` (`uniform` / `dense`) | 12 | 80 / 48 | 0 / 32 (**2 misses**) | **80 / 48** | 0 | **0** |
| `anthropic_messages` | `adversarial_boundary` (`ultra_dense` / `cjk_dense`) | 6 | 16 / 30 | not tested | **8 / 8** | 4 (`hard->soft`) | **0** (all 4 caught) |
| `openai_chat` | `boundary` (`uniform` / `dense`) | 12 | 80 / 48 | 0 / 32 (**2 misses**) | **80 / 48** | 0 | **0** |
| `openai_chat` | `adversarial_boundary` (`ultra_dense` / `cjk_dense`) | 6 | 16 / 30 | not tested | **8 / 8** | 4 (`hard->soft`) | **0** (all 4 caught) |
| `google_generate` | `boundary` (`uniform` / `dense`) | 12 | 82 / 50 | 1 / 31 (**2 misses**) | **82 / 50** | 0 | **0** |
| `google_generate` | `adversarial_boundary` (`ultra_dense` / `cjk_dense`) | 6 | 14 / 28 | not tested | **8 / 8** | 4 (`hard->soft`) | **0** (all 4 caught) |
| `codex_responses` | `boundary` (`uniform` / `dense`) | 12 | 86 / 54 | skipped (`unknown_window`) | **86 / 54** | 0 | **0** |
| `codex_responses` | `adversarial_boundary` (`ultra_dense` / `cjk_dense`) | 6 | 10 / 24 | not tested | **8 / 8** | 4 (`hard->soft`) | **0** (all 4 caught) |
| `astra_responses` | `boundary` (`uniform` / `dense`) | 12 | 86 / 54 | skipped (`unknown_window`) | **86 / 54** | 0 | **0** |
| `astra_responses` | `adversarial_boundary` (`ultra_dense` / `cjk_dense`) | 6 | 10 / 24 | not tested | **8 / 8** | 4 (`hard->soft`) | **0** (all 4 caught) |

On plain-text `boundary` cases, baseline's prefix bias (`+80`) is smaller than
the tokenizer-safe 1-byte/token suffix upper bound (`+136`), so the candidate
holds at baseline (`0` new misses, `0` worsened errors). On extreme-density
1-byte/token ASCII punctuation and CJK suffixes (`adversarial_boundary`), the
UTF-8 byte bound fixes all **20 baseline hard-limit misses** across all five
routes. On larger plain-text prefix over-estimates (`control/warm`, `+256`
bias), MAE still drops from `256` to `136`.

### 3.2 Synthetic opaque-prefix boundaries and tool loops (50 boundary + 6 control cases)

| Route | Shape | n | Baseline MAE | Candidate shadow MAE | Baseline crossings | Candidate crossings | New hard misses |
| --- | --- | ---: | ---: | ---: | --- | --- | ---: |
| `codex_responses` | `mid_window_clear` | 1 | 270,010 | **126** | `clear->soft: 1` | `clear->clear: 1` | 0 |
| `codex_responses` | `tool_loop_clear` | 1 | 280,005 | **535** | `clear->soft: 1` | `clear->clear: 1` | 0 |
| `codex_responses` | `new_opaque_small_clear` | 1 | 270,946 | **1,102** | `clear->soft: 1` | `clear->clear: 1` | 0 |
| `codex_responses` | `uniform` / `dense` / `ultra_dense` | 18 | ~270,000 | **126 / 94 / 30** | `hard->hard: 6` | `hard->hard: 6` | 0 |
| `astra_responses` | `mid_window_clear` / `tool_loop_clear` | 2 | 325,010 / 280,005 | **126 / 535** | `clear->soft: 2` | `clear->clear: 2` | 0 |
| `astra_responses` | `dense` / `ultra_dense` | 12 | ~325,000 | **94 / 30** | `hard->hard: 4` | `hard->hard: 4` | 0 |
| `anthropic_messages` | `mid_window_clear` (`redacted_thinking`) | 1 | 50,001 | **126** | `clear->soft: 1` | `clear->clear: 1` | 0 |
| `anthropic_messages` | `dense` / `ultra_dense` (`redacted_thinking`) | 12 | ~49,950 | **94 / 30** | `clear->hard: 2, soft->hard: 6` | `clear->soft: 2, soft->soft: 4, soft->hard: 2, hard->hard: 4` | 0 |

All six `opaque_control` safety checks stayed conservatively bounded:
`new_opaque_huge_hold` (`300,000` tokens of new opaque reasoning) remained
held (`soft`, `533,208`), while `rewritten_opaque`, `expired_opaque`,
`missing_usage_opaque`, `model_change_opaque`, and `unreadable_file_opaque`
all reverted to exact baseline (`soft`).

### 3.3 Six live Codex Responses holds (`observations.csv`, DR-6 compliant)

The six live 1.37.0 holds record aggregate counts only. Because the requests
were held before provider send, `actual_held_input`, `opaque_prefix_unchanged`,
and `true_threshold_crossing` are **unknown** for all six rows and are never
fabricated. On the observed evidence (`prefix_continuity="unknown"`), the
candidate safely retains exact baseline (`reason="prefix_continuity_unknown"`).
The right-hand columns report disclosed counterfactual sensitivity under three
explicit assumptions using the same shadow evaluator:

| Obs | Observed projected | Prior provider input | Ratio | Opaque chars (`chars/4`) | Observed shadow (`continuity=unknown`) | Counterfactual: 100% prefix unchanged | Counterfactual: 90% prefix / 10% new opaque | Counterfactual: 100% new opaque | Actual held / prefix unchanged / true crossing |
| ---: | ---: | ---: | ---: | ---: | --- | --- | --- | --- | --- |
| 1 | 497,358 | 233,006 | 2.13x | 1,042,088 (260,522) | 497,358 (`soft`) | 233,164 (`clear`, 1.00x) | 259,260 (`clear`, 1.11x) | 497,358 (`soft`) | `unknown` / `unknown` / `unknown` |
| 2 | 497,642 | 225,408 | 2.21x | 1,113,064 (278,266) | 497,642 (`soft`) | 225,566 (`clear`, 1.00x) | 253,436 (`clear`, 1.12x) | 503,713 (`soft`) | `unknown` / `unknown` / `unknown` |
| 3 | 496,136 | 237,550 | 2.09x | 966,352 (241,588) | 496,136 (`soft`) | 237,708 (`clear`, 1.00x) | 261,910 (`clear`, 1.10x) | 496,136 (`soft`) | `unknown` / `unknown` / `unknown` |
| 4 | 500,846 | 221,363 | 2.26x | 1,116,200 (279,050) | 500,846 (`soft`) | 221,521 (`clear`, 1.00x) | 249,470 (`clear`, 1.13x) | 500,846 (`soft`) | `unknown` / `unknown` / `unknown` |
| 5 | 499,229 | 220,337 | 2.27x | 1,110,512 (277,628) | 499,229 (`soft`) | 220,495 (`clear`, 1.00x) | 248,301 (`clear`, 1.13x) | 499,229 (`soft`) | `unknown` / `unknown` / `unknown` |
| 6 | 496,207 | 219,490 | 2.26x | 1,103,116 (275,779) | 496,207 (`soft`) | 219,648 (`clear`, 1.00x) | 247,270 (`clear`, 1.13x) | 496,207 (`soft`) | `unknown` / `unknown` / `unknown` |

For observation 1 (`proxy_had_prior_anchor=True`), the offline replay also
reproduces the exact live behavior: `usage_anchor` yields `233,041` while
baseline `estimator.estimate()` takes `max(497,358, 233,041) = 497,358`.

---

## 4. TRU-06 unknown document size separation

Verified across `tests/proxy/spend_guard/test_file_estimate_explanation.py`
with `socket.getaddrinfo` and `socket.socket.connect` blocked:

- **Inline valid PDFs:** Small PDFs forward using per-page allowances; larger
  inline PDFs (e.g., 40 pages on `claude-sonnet-4-5`) separate the known
  per-page floor (`60,001`) from uncertain per-page allowance (`122,720`),
  hold with `requires_approval: true`, and replay exact original bytes on `yes`.
- **Damaged / unknown-size inline PDFs:** Unreadable page counts fall back to
  window-capped allowance (`200,000`), report visible text separately
  (`1,000`), hold for approval, and replay exact bytes on `[TPK: allow=once]`.
- **URL and file-ID references across providers:** Tested Anthropic `document`
  (`file` and `url`), OpenAI Responses `input_file` (`file_id` and `file_url`,
  on both known-window `gpt-4.1` and unknown-window `gpt-5.3-codex`), OpenAI
  Chat `file` (`file_id`), and Gemini `fileData` (`fileUri`). Zero network
  fetches occur, private URLs/IDs never appear in 402 bodies, known input
  tokens stay separate from `allowance_tokens`, and approved holds replay exact
  wire bytes (verified in-process and through the loopback proxy).
- **Mixed attachments and hard-limit preservation:** Mixed text + inline PNG +
  valid inline PDF + URL reference cleanly sums all known tokens (`8,564`)
  separately from `allowance_tokens` (`200,000`). When known tokens alone
  reach the hard ceiling (`>= 200,000`), TokenPakGuard returns `hard_block`
  (`requires_approval: false`) even with `[TPK: allow=once]` or
  `[TPK: bypass=on]`.

---

## 5. Per-route rollback, non-interference, and SGR-11 recommendations

- **Per-route rollback:** Disabling any single route via `--disable <route>`
  or `disabled_routes` restores exact baseline projections byte-for-byte on
  both plain and opaque-prefix continuations (and sensitivity runs) while
  leaving all other routes unaffected.
- **Shadow non-interference:** Running `shadow_projection.project_shadow` and
  `guard_projection.compare` produces zero changes to live `estimator.estimate`,
  `usage_anchor` state, `orchestrator.evaluate` admission decisions, or wire
  bytes.
- **Residual bias documented:**
  1. Cold requests (no verified prior anchor) and NEW opaque items still count
     `encrypted_content` / `redacted_thinking` at 4 chars/token.
  2. Plain-text suffixes up to 128 chars carry up to ~104 tokens of
     conservative buffer on English prose because a tokenizer-free upper bound
     must protect against 1-byte/token dense inputs.
  3. Routes with `window = None` (`codex_responses`, `astra_responses`) remain
     governed by the `(500,000, 1,000,000)` `input + output` fallback until
     verified provider context-window metadata is published.
  4. None of the six routes yet have held-out completed provider usage pairs or
     context-rejection counts on live sessions.

### Per-route SGR-11 qualification matrix

| Route | Model | Verified window | Synthetic new hard misses | Held-out completed provider pairs | Context rejections measured | SGR-11 recommendation | Promotion gate |
| --- | --- | --- | ---: | ---: | --- | --- | --- |
| `codex_responses` | `gpt-5.3-codex` | `None` (`500k`/`1M` fallback) | **0** | 0 (6 count-only holds with `actual_held_input=unknown`) | No | **Retain baseline** (top priority for live shadow telemetry) | Collect completed Responses usage pairs + prefix-continuity trace + rejection counts; keep `window=None` unless provider publishes `max_input_tokens`. |
| `astra_responses` | `gpt-6.3-astra` | `None` (`500k`/`1M` fallback) | **0** | 0 | No | **Retain baseline** (priority shadow telemetry for opaque tool loops) | Collect completed Responses usage pairs + prefix-continuity trace + rejection counts. |
| `anthropic_messages` | `claude-3-5-sonnet-20241022` | `200,000` | **0** | 0 | No | **Retain baseline** (shadow-qualified for `redacted_thinking` prefixes once live pairs exist) | Collect held-out Anthropic usage pairs (with and without `redacted_thinking`) + rejection counts. |
| `openai_chat` | `gpt-4o-mini` | `128,000` | **0** | 0 | No | **Retain baseline** | Plain-text baseline already avoids hard misses; collect live pairs for dense/CJK suffix validation before promoting. |
| `google_generate` | `gemini-2.0-flash` | `1,000,000` | **0** | 0 | No | **Retain baseline** | Thought signatures are already modeled as allowances; collect live pairs before promoting. |
| `sonnet_documents` | `claude-sonnet-4-5` | `200,000` | **0** | 0 | No | **Retain baseline** (TRU-06 explanation active) | Preserve unverified document allowances; evaluate native token-counting endpoints under TRU-05 before reducing allowances. |
