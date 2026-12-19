# Record usage and check the receipts

Use the ingest API to save usage your application already measured. A successful
response gives you the IDs of entries written to the active profile. Ingest
makes no model request. These files are separate from the proxy's request
ledger and spend guard.

| Endpoint | Threaded proxy | Standalone ingest and query app |
| --- | --- | --- |
| `POST /ingest` | One entry | One entry |
| `POST /ingest/batch` | Array or an `events` envelope | Array |
| `GET /query/entries` and `GET /query/stats` | Use the standalone app with the same profile | Available |

The standalone app is included in the `serve` extra. Use the same base URL
and authentication settings as the service you are calling. Send UTF-8 JSON
with `Content-Type: application/json`. The threaded proxy refuses any other
media type with HTTP 415, and refuses a request with an `Origin` header, which
browsers send, with HTTP 403, so a web page cannot record usage in your profile.

## Start with one event

Send this JSON to `POST /ingest`.

```json
{"id":"demo-1","model":"demo-東京","agent":"Ada","tokens":25,"cost":0.125,"timestamp":"2026-03-04T18:11:09Z","extra":{"cache_tokens":10}}
```

The server confirms the ID after it syncs the entry.

```json
{"status":"ok","ids":["demo-1"]}
```

The required fields are a nonempty model name, a nonnegative integer token
count and a finite nonnegative cost in USD. Send numbers as JSON numbers.
The standalone app also takes a number in text, such as `"25"`. Zero is valid. You can include `agent`, `provider`, `session_id` and an
`extra` object. Objects and arrays in an entry can nest 64 levels deep, the
entry itself being the first. Omit the ISO 8601 timestamp to use the current
UTC time.

Omit `id` to get a generated UUID, or provide your own nonempty string.
Repeated IDs are allowed. Use a unique ID per event if you need to reconcile
a retry. The log appends every accepted event and performs no deduplication.

## Send a batch

Send a JSON array to `POST /ingest/batch`.

```json
[{"id":"demo-2","model":"demo-東京","tokens":25,"cost":0.125,"timestamp":"2026-03-04T18:12:00Z"},{"id":"demo-3","model":"demo-東京","tokens":0,"cost":0,"timestamp":"2026-03-04T18:13:00Z"}]
```

A batch accepts 1 to 1,000 entries. The threaded proxy limits each body to
1 MiB. For compatibility, that proxy also accepts `{"events":[...]}` on
either route. An empty `{"events":[]}` sent to `/ingest` is a no-op
that returns an empty list of IDs.

## Check what was saved

On the standalone app,
`GET /query/entries?start_date=2026-03-04&end_date=2026-03-04` returns
the saved rows. Check the IDs against the response. On a fresh profile,
`GET /query/stats?date=2026-03-04` shows three requests, 50 tokens and
$0.25 for the two examples above.

Each entry is one JSON line in `<active TokenPak home>/entries/YYYY-MM-DD.jsonl`.
The file uses the calendar date in the supplied timestamp.
`GET /query/rollups` reads a timestamp without a UTC offset as the server's
local time and reports its buckets in UTC. Set
`TOKENPAK_ENTRIES_DIR` to choose an explicit directory for both ingest
and query. Include only the metadata you want stored in plaintext. The query
routes read lines that end in `\n`, `\r\n` or `\r`. They skip, and log, a line
that is not a JSON object or nests deeper than the ingest limit, and return
HTTP 500 when a total is too large for a floating-point number.

## Handle failures without duplicating a batch

- A malformed request or a validation error returns a 4xx response before
  the first write. Correct the input before retrying.
- Consecutive entries for the same date in a batch are
  flushed and synced together. On Linux and macOS, before a server process
  returns its first IDs from a day file, it also syncs the entries directory
  and each directory above it that it can open, even when another process
  created the file. A storage failure returns HTTP 500. The
  response includes `ids` for the confirmed prefix, `failed_index` for the
  first unconfirmed position (zero-based), and `unconfirmed` for the number
  of attempted writes without confirmation. The standalone app nests these
  fields under `detail`.
- A failed sync or a lost connection can leave rows on disk. Compare your
  event IDs with the saved rows before resending anything. After an error
  the writer stops, so later groups have not been submitted.
