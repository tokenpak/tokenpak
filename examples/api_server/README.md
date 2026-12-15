# Local compression service

From this directory run `python -m pip install -r requirements.txt` and
`python server.py` after installing the matching TokenPak checkout. Open
[the API explorer](http://127.0.0.1:8000/docs). This standalone example
listens on loopback port 8000. It performs local compaction and keeps
in-process statistics. It has no provider forwarding, block registry or
TIP control endpoints.

| Request | Result |
| --- | --- |
| `GET /health` | Service readiness |
| `POST /compress` | Excerpt, four-character token estimates, elapsed time and cache hit |
| `POST /compress/conversation` | Text messages in their original order and aggregate estimates |
| `GET /stats` | In-process request and compression totals |

```json
{
  "text": "Keep the latest test failure. Review the log before editing.",
  "target_tokens": 12,
  "strategy": "heuristic",
  "preserve_code": true,
  "preserve_structure": true,
  "cache": true
}
```

A cache entry depends on the text, target, strategy and preservation flags.
Use `cache: false` to bypass the cache. Conversations preserve system
messages and the requested number of recent pairs. A target too small for
required content returns HTTP 422. Allow extra room for message headers,
tools and the generated reply.
