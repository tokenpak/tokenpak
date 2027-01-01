---
title: SGR-11 route qualification report for TokenPakGuard token projections
rung: 2
audience: TokenPak engineering and QA reviewers
updated: 2026-12-29
status: current
---

# SGR-11 route qualification report

This report summarizes the offline shadow evaluation (SGR-10), route-level
qualification evidence (SGR-11), and unknown-document separation verification
(TRU-06) for TokenPakGuard input projections.

**Live admission status:** No live default admission decision, threshold,
context window, or forwarded upstream provider wire byte was changed by the
shadow calibration work. Separately, TRU-06 (hardened in
this track) enriches client-facing 402/200 guard responses with
`input_breakdown` and explanatory text when an uncertain allowance or matching
prior provider count is present, without changing admission decisions or
forwarded provider bytes. All six routes **retain the baseline estimator**
until held-out completed provider usage pairs and context-rejection
measurements are collected on live traffic.

**Revision:** Sections 1 to 3.3 describe the estimator and the model catalog of
24 December 2026 (before 1.40.0), when no GPT-5 or later model had a context
window. TokenPak 1.40.0 has a window of 922,000 input tokens for the GPT-6 and
GPT-5.6 models that OpenAI publishes with that maximum input. This includes
`gpt-6.3-astra`, the model of `astra_responses`. `gpt-5.3-codex`, the model of
`codex_responses`, still has no window. The script was run again on 29 December
with the code of 1.40.0. Section 3.4 has the result and the rows that change.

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

### 1.2 Why the 6 live Codex Responses holds projected 2.09x–2.27x above prior input

On 1.37.0 (21–23 December 2026), six Codex Responses requests (`gpt-5.3-codex`,
unknown published context window -> fallback soft hold at `500,000`
`input + output`, i.e., `>= 495,904` input with default `4,096` output budget)
projected `496,136`–`500,846` input tokens after prior completed requests of
`219,490`–`237,550` tokens (`2.09x`–`2.27x`). Actual held-request token counts
and true threshold crossings are **unknown** (the requests were held before
sending). Two estimator mechanisms explain the `258,586`–`279,483` token gap
between the observed projection and the prior completed request input:

1. `estimator._content_tokens()` counts `reasoning.encrypted_content`
   ciphertext blobs (`966,352`–`1,116,200` characters) at 4 characters/token,
   attributing `241,588`–`279,050` estimated tokens to encrypted reasoning
   (consistent with a large over-count relative to the prior completed request
   input of `219,490`–`237,550`, though actual held-request input remains
   unknown).
2. `estimator.estimate()` computes `max(standalone, prior_count + suffix_est)`.
   For observation 1, where the proxy already held the prior provider count
   (`233,006`), the observed projection (`497,358`) and soft hold are
   consistent with `standalone` dominating an anchored projection under the
   synthetic replay (separate live `standalone` and live anchored operands were
   not recorded in the count-only observation; in a count-matched synthetic
   replay with a 128-byte suffix, `usage_anchor` yields a fixture-derived
   `233,041`, while `max()` selects `497,358`).

In addition, the earlier shadow candidate unconditionally skipped routes with
`window = None` (at that time `codex_responses` and `astra_responses`).

---

## 2. Safety-first shadow projection candidate

Implemented in `tokenpak/proxy/tokenpak_guard/shadow_projection.py` (internal
shadow helper; `__all__ = []`; zero public API or live-admission changes) and
replayed offline by `scripts/eval/guard_projection.py`:

- **Disjoint component decomposition:** Every standalone projection decomposes
  additively into `visible_and_structure + opaque + tools + tool_history + files + allowance == standalone`,
  alongside `estimated_cached` and `output_allowance`. OpenAI Chat `role="tool"`
  and `role="function"` messages are attributed to `tool_history`.
- **Provider-validated opaque recognition:** Opaque reasoning detection is
  restricted strictly to validated provider structures — top-level Responses
  `{"type": "reasoning", "encrypted_content": "<str>"}` in `input`, and direct
  Anthropic assistant `{"type": "redacted_thinking", "data": "<str>"}` content
  blocks (with no `text` key, Anthropic routes only) in `messages`. Counting
  and clearing operate on the exact same validated string field; lookalike
  `encrypted_content` keys inside tool arguments/results, malformed or mixed
  `data`/`text` blocks, non-string payloads, non-assistant roles, and OpenAI
  Chat messages remain in the visible byte budget.
- **Fail-safe prefix verification:** `prefix_continuity` defaults to
  `"unknown"`. Anchoring activates ONLY when `prefix_continuity == "verified"`,
  route, model, complete prior provider usage, warm cache
  (`cached_tokens > 0`), and canonical serialized prefix bytes (preserving
  tool order, key order, system/instructions, and prior opaque items) all match
  verbatim.
- **Unchanged prefix opaque anchoring:** When the verified prefix contains
  validated opaque reasoning items, those already-counted items anchor to
  `prior_count` instead of being recounted at 4 chars/token.
- **Conservative new-suffix upper bound:** Every newly appended visible suffix
  is bounded by its UTF-8 byte length plus turn framing overhead (an upper
  bound for byte-level BPE tokenizers; SentencePiece NFKC expansion of
  compatibility characters such as `U+FDFA` is a documented residual caveat).
  Low-density ASCII prose (at least 85% ASCII letters/spaces with no digits or
  code symbols) caps against `baseline`; punctuation/digit-dense, mixed
  alphanumeric (e.g. `"a1" * 64`), code, and non-ASCII suffixes remain
  unclamped in both branches so dense suffixes do not inherit baseline
  hard-limit misses (which can exceed `baseline` by design).
- **Strict conservative fallbacks:** Any new opaque item in the suffix stays
  conservatively counted at 4 chars/token (`paired_with_new_opaque`, or full
  baseline fallback when no unchanged prefix opaque items exist). Rewritten
  prefixes, compaction, model/route changes, an earlier request without a known
  route, client, profile or session, expired/unknown caches, stored
  history (`previous_response_id` / `conversation` / `item_reference`),
  unknown-size files, missing/partial/conflicting usage, malformed payloads
  (lone surrogates / deep nesting), and `unknown` prefix continuity always
  retain exact baseline.
- **No guessed windows:** in this evaluation, `codex_responses` and
  `astra_responses` keep `window = None` and fallback `(500,000, 1,000,000)`
  `input + output` thresholds. Since 1.40.0 this is a fixed choice of the
  script for `astra_responses` (`fixed_limits=True` in
  `scripts/eval/guard_cases.py`), because its model now has a published window.
  See section 3.4.

---

## 3. Offline evaluation results and exact denominators

Reproduced offline via `python -m scripts.eval.guard_projection --output <path>`
(network sockets blocked via audit hook):

| Coverage / safety metric | Count | Exact denominator | Notes |
| --- | ---: | ---: | --- |
| Total fixture cases | 220 | 220 | `public_fixture`: 4, `sgr03_stub`: 2, `file`: 4, `control`: 58, `boundary`: 60, `adversarial_boundary`: 30, `opaque_boundary`: 50, `opaque_control`: 6, `codex_observation`: 6 |
| Labeled synthetic cases (`label != None`) | 146 | 220 | Ground-truth labels exist only on synthetic fixtures |
| Unlabeled cases (`label == None`) | 74 | 220 | 58 `control` + 4 `file` + 6 `opaque_control` + 6 `codex_observation` |
| Newly missed hard limits (`new_miss`) | **0** | **34** | Eligible: labeled cases with `expected == "hard"` and `baseline == "hard"` (all 6 prior misses resolved) |
| Baseline hard misses fixed (`fixed_hard_miss`) | **20** | **20** | Eligible (`baseline_hard_miss_eligible_cases`): labeled cases with `expected == "hard"` and `baseline != "hard"` (all 20 `hard_+0`/`hard_+1` cases in `adversarial_boundary`) |
| Newly introduced false hard blocks (`new_false_hard`) | **10** | **69** | Eligible: labeled cases with `expected != "hard"` and `baseline != "hard"`; all 10 occur on `adversarial_boundary` `hard_-1` (`expected=soft`, `+8` framing crosses to `hard`) |

### 3.1 Synthetic plain-text and adversarial boundaries (90 labeled cases)

| Route | Fixture group | n | Baseline MAE | Prior shadow (`555dda12`) | Candidate MAE | Baseline crossings | Candidate crossings | New misses | Fixed misses | New false hard |
| --- | --- | ---: | ---: | --- | ---: | --- | --- | ---: | ---: | ---: |
| `anthropic_messages` | `boundary` (`uniform` / `dense`) | 12 | 80 / 48 | 0 / 32 (**2 misses**) | **80 / 48** | `clear->soft:2, soft->soft:4, soft->hard:2, hard->hard:4` | `clear->soft:2, soft->soft:4, soft->hard:2, hard->hard:4` | **0** | 0 | **0** |
| `anthropic_messages` | `adversarial_boundary` (`ultra_dense` / `cjk_dense`) | 6 | 16 / 30 | not tested | **8 / 8** | `soft->soft:2, hard->soft:4` | `soft->hard:2, hard->hard:4` | **0** | **4** | **2** (`hard_-1`) |
| `openai_chat` | `boundary` (`uniform` / `dense`) | 12 | 80 / 48 | 0 / 32 (**2 misses**) | **80 / 48** | `clear->soft:2, soft->soft:4, soft->hard:2, hard->hard:4` | `clear->soft:2, soft->soft:4, soft->hard:2, hard->hard:4` | **0** | 0 | **0** |
| `openai_chat` | `adversarial_boundary` (`ultra_dense` / `cjk_dense`) | 6 | 16 / 30 | not tested | **8 / 8** | `soft->soft:2, hard->soft:4` | `soft->hard:2, hard->hard:4` | **0** | **4** | **2** (`hard_-1`) |
| `google_generate` | `boundary` (`uniform` / `dense`) | 12 | 82 / 50 | 1 / 31 (**2 misses**) | **82 / 50** | `clear->soft:2, soft->soft:4, soft->hard:2, hard->hard:4` | `clear->soft:2, soft->soft:4, soft->hard:2, hard->hard:4` | **0** | 0 | **0** |
| `google_generate` | `adversarial_boundary` (`ultra_dense` / `cjk_dense`) | 6 | 14 / 28 | not tested | **8 / 8** | `soft->soft:2, hard->soft:4` | `soft->hard:2, hard->hard:4` | **0** | **4** | **2** (`hard_-1`) |
| `codex_responses` | `boundary` (`uniform` / `dense`) | 12 | 86 / 54 | skipped (`unknown_window`) | **86 / 54** | `clear->soft:2, soft->soft:4, soft->hard:2, hard->hard:4` | `clear->soft:2, soft->soft:4, soft->hard:2, hard->hard:4` | **0** | 0 | **0** |
| `codex_responses` | `adversarial_boundary` (`ultra_dense` / `cjk_dense`) | 6 | 10 / 24 | not tested | **8 / 8** | `soft->soft:2, hard->soft:4` | `soft->hard:2, hard->hard:4` | **0** | **4** | **2** (`hard_-1`) |
| `astra_responses` | `boundary` (`uniform` / `dense`) | 12 | 86 / 54 | skipped (`unknown_window`) | **86 / 54** | `clear->soft:2, soft->soft:4, soft->hard:2, hard->hard:4` | `clear->soft:2, soft->soft:4, soft->hard:2, hard->hard:4` | **0** | 0 | **0** |
| `astra_responses` | `adversarial_boundary` (`ultra_dense` / `cjk_dense`) | 6 | 10 / 24 | not tested | **8 / 8** | `soft->soft:2, hard->soft:4` | `soft->hard:2, hard->hard:4` | **0** | **4** | **2** (`hard_-1`) |

**Tradeoff disclosure:** On plain-text `boundary` cases, baseline's prefix bias
(`+80`) is smaller than the byte-level suffix bound (`+136`), so the candidate
holds at baseline (`0` new misses, `0` new false hard blocks). On extreme
1-byte/token punctuation (`"!" * 128`) and multi-byte CJK (`"中" * 40`)
`adversarial_boundary` cases, the unclamped UTF-8 byte bound fixes all **20
baseline hard-limit misses** (`hard_+0`/`hard_+1`), at the disclosed cost of
**10 new non-overridable hard blocks** at `hard_-1` (where `+8` framing tokens
push `hard - 1` to `hard + 7`). On unlabeled `control/warm` continuations
(`prior=800`, `standalone=1,056`), the candidate lowers the projection from
`1,056` to `936` (unlabeled control; not counted in MAE).

### 3.2 Synthetic opaque-prefix boundaries and tool loops (50 labeled boundary + 6 unlabeled control cases)

| Route | Shape | n | Baseline MAE | Candidate MAE | Baseline crossings | Candidate crossings | New misses | New false hard |
| --- | --- | ---: | ---: | ---: | --- | --- | ---: | ---: |
| `codex_responses` | `mid_window_clear` | 1 | 270,010 | **126** | `clear->soft: 1` | `clear->clear: 1` | 0 | 0 |
| `codex_responses` | `tool_loop_clear` | 1 | 280,005 | **535** | `clear->soft: 1` | `clear->clear: 1` | 0 | 0 |
| `codex_responses` | `new_opaque_small_clear` | 1 | 270,946 | **1,102** | `clear->soft: 1` | `clear->clear: 1` | 0 | 0 |
| `codex_responses` | `uniform` / `dense` / `ultra_dense` | 18 | ~270,000 | **126 / 94 / 30** | `clear->soft: 3, soft->soft: 6, soft->hard: 3, hard->hard: 6` | `clear->soft: 3, soft->soft: 6, soft->hard: 3, hard->hard: 6` | 0 | 0 |
| `astra_responses` | `mid_window_clear` / `tool_loop_clear` | 2 | 325,010 / 280,005 | **126 / 535** | `clear->soft: 2` | `clear->clear: 2` | 0 | 0 |
| `astra_responses` | `new_opaque_small_clear` | 1 | 325,946 | **1,102** | `clear->soft: 1` | `clear->clear: 1` | 0 | 0 |
| `astra_responses` | `dense` / `ultra_dense` | 12 | ~325,000 | **94 / 30** | `clear->soft: 2, soft->soft: 4, soft->hard: 2, hard->hard: 4` | `clear->soft: 2, soft->soft: 4, soft->hard: 2, hard->hard: 4` | 0 | 0 |
| `anthropic_messages` | `mid_window_clear` (`redacted_thinking`) | 1 | 50,001 | **126** | `clear->soft: 1` | `clear->clear: 1` | 0 | 0 |
| `anthropic_messages` | `new_opaque_small_clear` (`redacted_thinking`) | 1 | 50,933 | **1,130** | `clear->soft: 1` | `clear->clear: 1` | 0 | 0 |
| `anthropic_messages` | `dense` / `ultra_dense` (`redacted_thinking`) | 12 | ~49,950 | **94 / 30** | `clear->hard: 2, soft->hard: 6, hard->hard: 4` | `clear->soft: 2, soft->soft: 4, soft->hard: 2, hard->hard: 4` | 0 | 0 |

All six unlabeled `opaque_control` safety checks stayed conservatively bounded:
`new_opaque_huge_hold` (`300,000` tokens of new opaque reasoning) remained
held (`soft`, `533,208`), while `rewritten_opaque`, `expired_opaque`,
`missing_usage_opaque`, `model_change_opaque`, and `unreadable_file_opaque`
all reverted to exact baseline (`soft`).

### 3.3 Six live Codex Responses holds (`observations.csv`, DR-6 compliant)

The six live 1.37.0 holds record aggregate counts only. Because the requests
were held before provider send and cache/output counts were not recorded,
`prior_cache_read`, `prior_output_tokens`, `actual_held_input`,
`opaque_prefix_unchanged`, and `true_threshold_crossing` are all **`unknown`**
on every observed row and are never fabricated. On the observed evidence
(`prefix_continuity="unknown"`, no synthesized cache/output usage), the
candidate safely retains exact baseline (`reason="route_unknown"`: the client,
profile and session of the earlier request were not recorded).

The right-hand columns are **counterfactual illustrations of the mechanism**,
not live evidence: they inject disclosed synthetic assumptions (warm 50% cache
hit, `output_tokens=7`, and a 128-byte ASCII continuation suffix) to illustrate
how the candidate responds under three prefix/new-opaque splits:

| Obs | Observed projected | Prior provider input | Ratio | Opaque chars (`chars/4`) | Observed shadow (`continuity=unknown`, `cache=unknown`) | Counterfactual illustration: 100% prefix unchanged | Counterfactual illustration: 90% prefix / 10% new opaque | Counterfactual illustration: 100% new opaque | Unavailable observed fields (`prior_cache_read`, `prior_output_tokens`, `actual_held_input`, `opaque_prefix_unchanged`, `true_threshold_crossing`) |
| ---: | ---: | ---: | ---: | ---: | --- | --- | --- | --- | --- |
| 1 | 497,358 | 233,006 | 2.13x | 1,042,088 (260,522) | 497,358 (`soft`) | 233,164 (`clear`, 1.00x) | 259,260 (`clear`, 1.11x) | 497,358 (`soft`) | all `unknown` |
| 2 | 497,642 | 225,408 | 2.21x | 1,113,064 (278,266) | 497,642 (`soft`) | 225,566 (`clear`, 1.00x) | 253,436 (`clear`, 1.12x) | 503,713 (`soft`)* | all `unknown` |
| 3 | 496,136 | 237,550 | 2.09x | 966,352 (241,588) | 496,136 (`soft`) | 237,708 (`clear`, 1.00x) | 261,910 (`clear`, 1.10x) | 496,136 (`soft`) | all `unknown` |
| 4 | 500,846 | 221,363 | 2.26x | 1,116,200 (279,050) | 500,846 (`soft`) | 221,521 (`clear`, 1.00x) | 249,470 (`clear`, 1.13x) | 500,846 (`soft`) | all `unknown` |
| 5 | 499,229 | 220,337 | 2.27x | 1,110,512 (277,628) | 499,229 (`soft`) | 220,495 (`clear`, 1.00x) | 248,301 (`clear`, 1.13x) | 499,229 (`soft`) | all `unknown` |
| 6 | 496,207 | 219,490 | 2.26x | 1,103,116 (275,779) | 496,207 (`soft`) | 219,648 (`clear`, 1.00x) | 247,270 (`clear`, 1.13x) | 496,207 (`soft`) | all `unknown` |

\*Note on observation 2 (`100% new opaque` counterfactual = `503,713` vs
observed `497,642`): in observation 2, `non_opaque_projected` (`219,376`) is
`6,032` tokens below `previous_request_input` (`225,408`), so when all
`278,266` opaque tokens are placed in the suffix of the count-matched synthetic
body, `usage_anchor` (`225,408 + 278,266 + 39 = 503,713`) exceeds standalone
(`497,642`) and baseline `max()` selects `503,713`.

For observation 1 (`proxy_had_prior_anchor=True`), replaying the count-matched
synthetic body calibrated to `497,358` with only `{"input_tokens": 233,006}`
recorded as an anchor (no fabricated cache/output fields) produces a
fixture-derived anchor projection of `233,041` (`233,006 + 35`), illustrating
why baseline `max(497,358, 233,041)` still selects `497,358`.

### 3.4 Run of 29 December 2026 with the code of 1.40.0

The script gives the same result with 1.39.2 and with the code of 1.40.0: all 220
cases, all counts of section 3 and all route decisions are equal. Only the
checksum of the model catalog is different. The script measures `astra_responses`
with the fixed limits, as before, and leaves out the 1.40.0 rule that encrypted
reasoning causes no hard stop by tokens.

A second run used the published window of `gpt-6.3-astra`. For this run only,
`fixed_limits=True` was removed from the route in a copy of the script. The cases
at a limit are built again around the new limits. These values of `astra_responses`
change. All other routes stay the same, and so do all errors (MAE).

| `astra_responses` | Fixed limits | Window of 1.40.0 |
| --- | --- | --- |
| Window | `None` | `922,000` |
| Limits (hold, hard stop) | `500,000`, `1,000,000` input + output | `829,800`, `922,000` input |
| New hard misses (eligible) | 0 / 8 | 0 / 8 |
| Fixed baseline hard misses | 4 / 4 | 4 / 4 |
| New false hard blocks (eligible) | 2 / 19 | 2 / 13 |
| Baseline crossings, `mid_window_clear`, `tool_loop_clear` and `new_opaque_small_clear` | `clear->soft: 3` | `clear->clear: 3` |
| Baseline crossings, `opaque_boundary` `dense` / `ultra_dense` | `clear->soft: 2, soft->soft: 4, soft->hard: 2, hard->hard: 4` | `clear->hard: 2, soft->hard: 6, hard->hard: 4` |
| Candidate crossings, `opaque_boundary` `dense` / `ultra_dense` | `clear->soft: 2, soft->soft: 4, soft->hard: 2, hard->hard: 4` | no change |
| Baseline crossings, two unpaired `sgr03_stub` cases | `clear->soft: 2` | `clear->clear: 2` |

With this window, the total of the eligible cases for new false hard blocks in
section 3 is 63, not 69. The counts of new misses (0), fixed misses (20) and new
false hard blocks (10) do not change.

The `hard` results of the baseline in the `opaque_boundary` row come from the script,
which counts encrypted reasoning for the hard stop. The guard of 1.40.0 does not do
that. These are synthetic cases. They are no measurement of a provider, and the
recommendation for the route stays **retain baseline**.

---

## 4. TRU-06 unknown document size separation

Verified across `tests/proxy/spend_guard/test_file_estimate_explanation.py`
with `socket.getaddrinfo` and `socket.socket.connect` blocked:

- **Inline valid PDFs:** Small PDFs (1, 20 pages) forward with per-page
  allowances; larger inline PDFs (40 pages on `claude-sonnet-4-5`) separate the
  known per-page floor (`60,001`) from uncertain allowance (`122,720`), hold
  with `requires_approval: true`, and replay exact original bytes on `yes`.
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
  valid inline PDF + URL reference cleanly sums known tokens (`8,564`)
  separately from `allowance_tokens` (`200,000`). When known tokens alone reach
  the hard ceiling (`>= 200,000`), TokenPakGuard returns `hard_block`
  (`requires_approval: false`) even with `[TPK: allow=once]` or
  `[TPK: bypass=on]`.
- **Live-path hardening verified:** `earlier_hold_expired` message override is
  gated on live `pending is not None` and `requires_approval=True`;
  `_describe_input` is crash-proof on missing/malformed dict fields, preserves
  `"thought signatures"` wording and singular `"1 token is"` grammar, and ties
  the `"even without the allowance"` sentence strictly to allowance-excluding
  hard-limit reasons; `_repeat_block` uses `_json_output.dumps` and catches
  `AttributeError`; `RequestAccounting.admit()` preserves `prior_count` on
  precomputed hard-block paths; and repository-wide grep confirmed zero stale
  `_estimate_anchored` callers.

---

## 5. Per-route rollback, non-interference, and SGR-11 recommendations

- **Per-route rollback:** Disabling any single route via `--disable <route>`
  or `disabled_routes` restores exact baseline projections byte-for-byte on
  both plain and opaque-prefix continuations (and counterfactual illustrations)
  while leaving all other routes unaffected.
- **Shadow non-interference:** `compare()` isolates each fixture under a unique
  temporary scope and removes that scope from `usage_anchor._ANCHORS` in a
  `finally` block; running `shadow_projection.project_shadow` and
  `guard_projection.compare` leaves unrelated `usage_anchor` entries, live
  `estimator.estimate` outputs, `orchestrator.evaluate` admission decisions,
  and forwarded provider bytes unchanged.
- **Residual bias and limitations documented:**
  1. Cold requests (no verified prior anchor) and NEW opaque items still count
     `encrypted_content` / `redacted_thinking` at 4 chars/token.
  2. Byte-level UTF-8 bounds guarantee no under-count for byte-level BPE, but
     SentencePiece NFKC normalization can expand compatibility characters (e.g.
     `U+FDFA` expands from 3 UTF-8 bytes to 18 characters).
  3. On extreme dense/CJK suffixes at `hard - 1`, the `+8` framing margin
     introduces non-overridable false hard blocks (10 / 69 eligible cases in
     this synthetic suite) as the tradeoff for catching 20 / 20 baseline hard
     misses at `hard + 0` and `hard + 1`. Note also that synthetic
     `adversarial_boundary` labels are `prior + suffix_bytes` without turn
     framing, so the 10 `hard - 1` false hard blocks reflect the `+8` framing
     margin against unframed synthetic labels.
  4. Strict canonical byte-exact prefix matching and single-turn plain-text
     gating are intentionally conservative; multi-turn chat
     continuations (`assistant + user`), non-compact client JSON, and
     Responses `input_text` blocks fall back to baseline until live traces
     qualify broader normalization.
  5. Models without a window, such as `gpt-5.3-codex` (`codex_responses`), remain
     governed by `(500,000, 1,000,000)` `input + output` fallback thresholds.
     Since 1.40.0 the window of 922,000 tokens governs `gpt-6.3-astra`
     (`astra_responses`). Fixed limits that a user sets also count for it.
  6. None of the six routes yet have held-out completed provider usage pairs or
     context-rejection counts on live sessions.

### Per-route SGR-11 qualification matrix

| Route | Model | Verified window | Labeled / total cases | New hard misses (eligible) | Fixed baseline hard misses | New false hard blocks (eligible) | Held-out completed provider pairs | Context rejections measured | SGR-11 recommendation | Promotion gate |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | --- | --- | --- |
| `codex_responses` | `gpt-5.3-codex` | `None` (`500k`/`1M` fallback) | 40 / 64 | **0 / 10** | 4 / 4 | 2 / 21 (`hard_-1`) | 0 (6 count-only holds, `actual_held_input=unknown`) | No | **Retain baseline** (top priority for live shadow telemetry) | Collect completed Responses usage pairs + prefix-continuity trace + rejection counts; keep `window=None` unless provider publishes `max_input_tokens`. |
| `astra_responses` | `gpt-6.3-astra` | `922,000` since 1.40.0 (the counts in this row are for the `500k`/`1M` fallback; see section 3.4) | 35 / 47 | **0 / 8** | 4 / 4 | 2 / 19 (`hard_-1`) | 0 | No | **Retain baseline** (priority shadow telemetry for opaque tool loops) | Collect completed Responses usage pairs + prefix-continuity trace + rejection counts. |
| `anthropic_messages` | `claude-3-5-sonnet-20241022` | `200,000` | 33 / 43 | **0 / 8** | 4 / 4 | 2 / 11 (`hard_-1`) | 0 | No | **Retain baseline** (shadow-qualified for `redacted_thinking` once live pairs exist) | Collect held-out Anthropic usage pairs (with and without `redacted_thinking`) + rejection counts. |
| `openai_chat` | `gpt-4o-mini` | `128,000` | 19 / 33 | **0 / 4** | 4 / 4 | 2 / 9 (`hard_-1`) | 0 | No | **Retain baseline** | Collect live pairs covering multi-turn continuations and mixed/CJK suffixes before promoting. |
| `google_generate` | `gemini-2.0-flash` | `1,000,000` | 19 / 29 | **0 / 4** | 4 / 4 | 2 / 9 (`hard_-1`) | 0 | No | **Retain baseline** | Thought signatures are already modeled as allowances; collect live pairs and validate SentencePiece NFKC behavior before promoting. |
| `sonnet_documents` | `claude-sonnet-4-5` | `200,000` | **0 / 4** | **unmeasured (0 labeled)** | **unmeasured (0 labeled)** | **unmeasured (0 labeled)** | 0 | No | **Retain baseline** (TRU-06 explanation active) | Preserve unverified document allowances; evaluate native token-counting endpoints under TRU-05 before reducing allowances. |
