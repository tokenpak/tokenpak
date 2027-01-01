---
title: Media estimates and context approvals
rung: 2
audience: Developers using TokenPakGuard in coding agent sessions
updated: 2026-12-19
status: current
---

# Media estimates and context approvals

For developers using long coding agent sessions, TokenPakGuard estimates images
from their pixel dimensions and uses the previous
completed request's provider usage as an input floor. This reduces false blocks
from large image encodings while keeping the context hard stop in place.

## Images and documents

Images count wherever they occur: as top-level content, inside Anthropic
`tool_result` content, as Responses `input_image` blocks, or as OpenAI Chat
`image_url` parts. Repeated images count each time. Encoded byte length never determines an image's token count.

The proxy reads bounded PNG, JPEG, GIF and WebP headers without decoding pixels.
It does not fetch URLs or file IDs. If dimensions are unavailable, it uses the
cost of a photo of 12 megapixels (4,240 x 2,832) for the selected model and detail
level as an [allowance](#sizes-that-the-request-does-not-show).

The formulas below follow provider documentation retrieved on December 18, 2026:

- [Anthropic vision](https://platform.claude.com/docs/en/build-with-claude/vision)
  and [vision coordinates](https://platform.claude.com/docs/en/build-with-claude/vision-coordinates):
  `ceil(width / 28) * ceil(height / 28)` after aspect-preserving resizing.
  Models before Claude 4.7 use a 1,568-pixel edge limit and 1,568-token cap.
  Claude 4.7 and later use a 2,576-pixel edge limit and 4,784-token cap.
  Unrecognized Claude versions use the larger cap.
- [OpenAI images and vision](https://developers.openai.com/api/docs/guides/images-vision):
  patch models use 32-pixel patches, the documented model/detail resize budget,
  and a model multiplier rounded up to whole tokens. For `gpt-6-astra`, `high`
  uses at most 2,500 patches, a 65,535-pixel edge limit, and a 1.2 multiplier:
  at most 3,000 tokens. `auto` and `original` use the documented 30,000-patch
  acceptance ceiling, or 36,000 tokens. `low` fits within 512 pixels.
  Other supported families use their published limits in `media.py`.
  Tile models resize within 2,048 pixels and then a 768-pixel short edge,
  without enlarging smaller images; cost is base tokens plus the number of
  512-pixel tiles times tile tokens. The largest supported tile cap is 48,169
  tokens (`gpt-4o-mini`). The guide gives no rule for a model that it does not
  list. A GPT model with a version number of 5.6 or higher gets the rules of
  `gpt-6-astra`; other unlisted models get an allowance of 48,169 tokens.
- [Gemini tokens](https://ai.google.dev/gemini-api/docs/tokens),
  [images](https://ai.google.dev/gemini-api/docs/image-understanding) and
  [media resolution](https://ai.google.dev/gemini-api/docs/media-resolution?generate-content=true)
  (retrieved on December 19, 2026): from Gemini 3 on an image costs 1,120 tokens,
  or the published number of the `mediaResolution` that the file or the request
  sets. For earlier models the pages do not agree. So 258 tokens count as input,
  and the rest of the tiles (258 tokens each) as an allowance. The side of a tile
  is the short side of the image divided by 1.5, from 256 to 768 pixels. `LOW` is
  64 tokens and `MEDIUM` is 256
  ([API reference](https://ai.google.dev/api/generate-content)).

If patch rounding degenerates for an extremely narrow image, the estimate uses
the selected cap. The caps bound an estimate; they do not certify that an image
meets a provider's upload or dimension requirements.

PDFs use 3,000 text tokens plus one page image per page. Anthropic's
[PDF guide](https://platform.claude.com/docs/en/build-with-claude/pdf-support)
describes typical text costs of 1,500–3,000 tokens per page, plus at most 1,568
tokens for the page image. Of each page, 1,500 tokens count as known and the
rest as an allowance. OpenAI's
[file guide](https://developers.openai.com/api/docs/guides/file-inputs) gives no
text size, so only the cost of a small page image counts as known there. The
`detail` of the file selects the image cost: without it, `high` from GPT-5.6 on
and `low` for earlier models. This is a conservative estimate, not an exact PDF
tokenizer.

Gemini counts 560 tokens for each PDF page, or the number of the selected
resolution, and 258 tokens before Gemini 3. Sound in the request is an allowance
by its size. A video is an allowance too, and so is sound, a PDF or an earlier
model's image with an address: one hour of sound or video, 1,000 pages, or 24
tiles. A longer video can cost more. If `videoMetadata` has an end, only the
seconds up to it count, with the `fps` of the request (Google's default is one
frame for each second). Google does not publish the size of the thought signatures
that a client sends back: the allowance is one token for each 4 characters.

The text of `cachedContent` counts from the first answer on, for requests that name
the same content. A request without that name has its text in it, so the guard does
not use the count of the earlier one. The same rule applies to the `cached_content`
of Google's Chat Completions address, to a stored `prompt` of OpenAI, and to the ID of
each `item_reference`. If another question names the same content, the old count stays
as an allowance, which you can approve.

The built-in PDF reader takes the page count from the page tree, also when the
tree is inside a compressed object stream. It reads files of up to 32 MiB and up
to 64 MiB of decompressed object streams, and does not render pages. If a file
shows more than one page tree or more page objects than its tree (an old revision,
an attached file), the lowest number counts as input and the rest as an allowance.
A page that was saved again, for example with a comment, counts once.
URLs, file IDs and PDFs with a part that the reader does not know (damaged,
encrypted, encoded in another way, a page count that is stored in another object)
get an allowance of 600 pages, the largest page limit in the Anthropic guide.

Plain-text document sources and other text files count as text. OpenAI reads the
first 1,000 rows of a CSV or TSV file, so for its models only the header and those
rows count. A quoted cell can hold line ends. Where one starts depends on the
separator: if the header or a quoted cell shows another one than a comma and the
two give different rows, the difference is an allowance. An office file gets an allowance for its
decompressed content without pictures, four bytes per token.
Other binary files get an allowance of one token per byte.

### Sizes that the request does not show

An allowance stands for input whose size the guard cannot see. It is never
larger than the model's context window, or 1,000,000 tokens when the window is
unknown and for the GPT-6 and GPT-5.6 models with a window. The session cap and rolling caps count it. A request that reaches the
context hard stop, the token hard stop or `hard_block_cost_usd` only with its
allowance is held for approval instead of refused. `yes` and `[TPK: allow=once]`
release it; a persistent grant does not lift a dollar limit. A client that sends
no session ID cannot answer a hold, so it needs `[TPK: allow=once]` in the
request itself. Google's own clients send none. Give them the header
`X-TokenPak-Session` with an ID for each conversation.

When a hold or `[TPK: estimate=on]` shows an allowance, `input_breakdown` gives
the estimated input before the allowance and the allowance in tokens. Add those
two numbers to get the projected input. For example, one estimated token plus a
200,000-token allowance projects 200,001 input tokens. A file ID or URL alone
does not establish a document's size or grant permission to retrieve it.
The field `explanation` puts these numbers next to the limit that applied. See
[why, and whether something was sent](tokenpak-guard.md#why-and-whether-something-was-sent).
TokenPak leaves the reference alone. To check a smaller request under the same
limit, omit the file or include a shorter text extract.

A matching earlier provider count appears separately as
`prior_provider_input_tokens`. It can already contribute to the estimate. Do
not add it again or treat it as a measurement of a new file.

After the first completed answer, the provider's count replaces the allowance
for the rest of the conversation. The allowance comes back when the history is
rewritten with the file still in it, and after a proxy restart. Only the counts
of Anthropic, OpenAI and Google themselves do this. A gateway or a custom provider can
count the text alone, so the guard asks for each request with such a file.

### Other content

Tool calls, function calls, reasoning and refusals in OpenAI Chat messages count
as text. Audio counts by its length. How many seconds that is depends on the
encoding, so one token per 19,200 bytes counts as known, and the rest up to one
token per 125 bytes as an allowance. Audio that is not in the request gets an
allowance of 200,000 tokens.

Encrypted reasoning (the `encrypted_content` of an item with the type `reasoning`) in the input
of an OpenAI Responses request counts as one token for each 4 characters, most often more than its real size. It counts in every hold and every limit in
dollars, but not in a hard stop by tokens. `input_breakdown` shows it as
`encrypted_reasoning_tokens`. It is a part of `estimated_input_without_allowance`,
not of the allowance. After an answer, the provider's count has its real size.

Thinking and redacted-thinking content also count. Other text, including code
and tool JSON, uses a character heuristic and may undercount without a usage
anchor. Estimates are not a substitute for measured provider usage or bills.

## Observed usage anchors

For an explicit session ID and the same model, the next projection is:

```text
max(structural input estimate without files that the provider already counted,
    previous provider total input + structural estimate of appended content)
```

Anthropic total input includes input, cache-read and cache-creation tokens.
OpenAI and Gemini input totals already include cached tokens. Chat Completions responses
that report `prompt_tokens` establish anchors too; a streamed one does so only
when the client asks for usage (`stream_options.include_usage`). Only
successful, complete responses of Anthropic, OpenAI and Google establish anchors; failed
responses, incomplete streams and responses of a gateway or a custom provider do
not.

A session can hold several conversations at a time, such as a main conversation,
its subagents, and requests that a client sends in the background with the same
history. A conversation keeps up to 8 anchors, spread over its length, so a request
that branches off an earlier point (a rewind, a question after a background
request) still finds a count. The first anchor that includes a file of unknown size
stays as long as another one can go, so the guard does not ask about the file again.
A session keeps its 128 newest anchors per model.
The process keeps anchors for at most 256 sessions and models. An anchor
contains token totals, history length, a history digest, overhead count, the
estimate of the same request and the request start time. It retains no request
text or media in this cache. A delayed completion cannot replace the
anchor of a newer request with the same history. Restarting the proxy clears the
cache; it warms on subsequent completed requests. Existing held-request storage remains separate.

Matching history prefixes identify appended content without storing history.
Cache-control markers and their placement do not affect that match. Neither does
the shape in which a client sends the same content: text as a string or as a
block, a reply on its own or merged into the message that was held, and a
directive that the proxy removed before the send. Moving a marker never adds the
full history to the previous usage again. Only the part that the provider has
already counted can be priced as cached.

If you edit a question, or go back some turns, the projection starts at an earlier
anchor. The new part can hold the same text as the part that it replaces, so it
gets the same ratio of observed to estimated input (at most 4) as that part. What
the replaced part cost above its estimate stays as an allowance, as far as the new
part can hold the cause:

- The same text: up to four times the estimate of the text.
- The same file: up to four times the allowance of the files in the new part. The
  guard does not compare files, so this also applies when another file takes its
  place.
- The content of a file that is gone: new text of at least a quarter of the old cost
  can cost as much as the old part did.

There is no such limit when the request names stored content, or when the replaced
part cost more than four times its estimate and allowance together, because the
request then does not show all of its input.

If history is rewritten or compacted, or a new subagent starts, the last observed
input says nothing about the new request. The projection is then the structural
estimate of the request, multiplied by the ratio of observed to estimated input
of the last completed request. The ratio is limited to 4, and the projection is
never below the structural estimate. If the last request held files of unknown
size, the ratio is a range: its lower end counts as input and the rest as an
allowance. If the last request cost more than four times its estimate, or the
new one names stored content (`item_reference`, a stored `prompt`), the provider
adds content that the request does not show. The last observed input then stays
as an allowance.
Responses requests using `previous_response_id` or `conversation` continue
history that the provider stores, so they add their supplied input to the last
observed input.

## Approvals during a hold

Every approval, including a bare `yes`, re-checks the request against current
limits before sending. A one-request approval lifts the context-percent soft
block, the token soft band (used when the model's window is unknown, or when you
set it for a GPT-6 or GPT-5.6 model with a window), and the
opt-in `block_cost_usd` soft band. Context and token hard stops,
`hard_block_cost_usd`, the session cap and rolling caps remain binding. These
unliftable blocks return `requires_approval: false`, offer no approval prompt
and store no hold. The exception is a request that reaches a hard stop or
`hard_block_cost_usd` only with its
[allowance](#sizes-that-the-request-does-not-show), or a token hard stop only with
its [encrypted reasoning](#other-content): it is held, and a one-request
approval releases it. An estimator error blocks the request before provider send.

Put a `[TPK: ...]` directive at the start of the first text segment in the **latest user
turn**. Segments with only `<system-reminder>` or `<task-notification>` content do
not count. This applies to Anthropic messages, Responses input and Gemini contents. If the client
merges your message into the held question, the start of your message counts.

- `yes` approves one unexpired held request. The proxy replays its original
  bytes. It does not create a grant for subsequent requests.
- `[TPK: allow=once]` also replays one unexpired held request. If a different
  approval scope cannot release a soft band, the original hold remains;
  another hold is not added.
- A turn containing only tool results, `<task-notification>` or
  `<system-reminder>` content repeats the original block message and keeps the
  hold. It does not count as a human approval or an ambiguous reply.
- After the hold expires, a positive reply can approve the current request
  when its projected input is no more than the expired projection plus 10% of
  the model's window. Expired request bytes are never replayed. Larger growth
  creates a new hold explaining that the earlier hold expired. Retrying the
  rejected late reply cannot approve that replacement hold.
- `[TPK: allow=15m]` grants context-percent approval for 15 minutes, once for its message.
  `[TPK: allow=session]` grants it for the explicit session ID. These grants
  persist in the existing guard database and are scoped to session, model,
  deployment and agent. They bypass only the context-percent soft block; hard stops,
  other token bands, dollar limits, session limits and rolling caps still apply.
- Optional `max=Nk_tokens` or `max=$X` limits constrain a persistent grant. The
  dollar allowance is reduced by estimated cost when the grant is used.
  `[TPK: cancel]` or a negative response to a hold revokes the scoped grant.

Session grants require a distinct session ID for each new conversation. A
grant survives a proxy restart and ends when revoked or its limit is exhausted;
the proxy cannot infer when a client has closed a conversation.

Holds belong to their session, model, deployment and agent scope. A hold in another
scope does not block the current request. After expiry, new text supersedes
the hold and receives a fresh evaluation; `no` or `[TPK: cancel]` clears it.
Late approvals still obey the growth boundary and all current caps. Background
turns in the same scope continue to re-show the held response.

## Compare estimates with provider counts

You can let the proxy record how far its estimates are from what the provider counted. This is
off by default. Switch it on in the config file and restart the proxy:

```yaml
estimate_pairs:
  enabled: true
```

`TOKENPAK_ESTIMATE_PAIRS=1` does the same and wins over the file. The record changes no decision, no
request and no answer. It needs an enabled TokenPakGuard. After the answer was sent, a background
thread measures the request and writes one row to `estimate_pairs.db` in the TokenPak home:

- the estimate that the guard used, the estimate of the request alone, and the last provider count plus
  the new part, with the version of the estimator
- the input, cached input and output that the provider counted, or that no complete count came
- the route, the context window, and the name of the model, or `other` if the model catalog does not have it
- the estimated tokens of visible text, encrypted reasoning, tools, tool history, files, the allowance
  and the output
- which part is the largest, and marks for a warm or expired cache, a changed history, a compaction, new
  encrypted reasoning and a changed model

A row has no text, session, path or file name. A new row removes rows older than 90 days and
all but the newest 20,000. Each start of the proxy removes rows older than 90 days too, also when the setting
is off. To delete all of them, switch the setting off, stop the proxy and delete the file.

From a source checkout, this prints the errors by route and shape and how often an estimate and the real
count are on different sides of your present token limits:

```bash
python scripts/eval/guard_pairs.py
```

Read the marks with care:

- Only requests to the official addresses of Anthropic, OpenAI, ChatGPT and Google are evidence. Requests to a
  server on this computer and to other addresses are in sections of their own. After such an
  answer, the later requests with the same session and model are no evidence either until the proxy restarts,
  because the guard can use the earlier count.
- A held request that was never sent has no provider count, so the report cannot show it.
- TokenPak keeps no text to compare. A history that continues no earlier request is `unmatched`: the
  client rewrote it, or it is another conversation of the session, such as a subagent. A `likely`
  compaction is such a history of at most half the size. `marked` means that the request has a compaction item.
- A cache is `expired` if the provider read nothing from it for a continued request after 5 minutes or more,
  and `missed` before that.
- A group under 20 rows shows only `too few`, and a section under 20 pairs has no numbers of missing rows. The result is the sample of one user, not a general error rate.
