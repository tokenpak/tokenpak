# FastAPI middleware

From this directory run `python -m pip install -r requirements.txt` and
`python app.py`. Open the [interactive API](http://127.0.0.1:8000/docs).

Send a JSON `prompt` to `/v1/completions` or a `query` to `/v1/search`.
The middleware buffers a JSON body and compacts the top-level fields above
the threshold. The route receives the replacement body. Compare the route's
token estimate with the `X-TokenPak-Compressed-Tokens` response header.

The separate `/demo/compress` endpoint accepts `text` and returns both counts
and the complete result. This example uses a four-character estimate and
performs no model calls. Limit request body sizes when adapting this pattern.
