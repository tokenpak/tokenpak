# Flask request compression

From this directory run `python -m pip install -r requirements.txt` and
`python app.py`. The local server listens on port 5000.

| POST path | JSON field | Processing |
| --- | --- | --- |
| `/v1/complete` | `prompt` | A route decorator |
| `/v1/chat` | `message` | A request hook for the chat route |
| `/demo/compress` | `text` | A decorator with no minimum size |

The route reads the excerpt from `flask.g.text`. The original JSON stays
available. Use one hook per field to avoid applying compression twice.
The `X-TokenPak-*` response headers contain four-character token estimates.
