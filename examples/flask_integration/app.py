"""Flask patterns for local compression with per-request measurements."""

import functools

from flask import Flask, g, jsonify, request

from tokenpak import HeuristicEngine

app = Flask(__name__)
_engine = HeuristicEngine()


def prepare(field: str, min_tokens: int):
    """Keep the original request intact. Expose a single local excerpt via flask.g."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get(field), str) or not data[field]:
        return jsonify({"error": f"Provide a nonempty '{field}' string"}), 400
    text = data[field]
    before = len(text) // 4
    try:
        g.text = _engine.compact(text) if before >= min_tokens else text
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 422
    g.before = before
    g.after = len(g.text) // 4
    g.savings = int((1 - g.after / before) * 100) if before else 0


def compress_input(field: str, min_tokens: int = 30):
    """Apply the transformation to a specific route."""

    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            error = prepare(field, min_tokens)
            if error is not None:
                return error
            return fn(*args, **kwargs)

        return wrapper

    return decorator


@app.before_request
def auto_compress():
    # The decorator already handles the other routes. Apply just one pass.
    if request.endpoint == "chat":
        return prepare("message", min_tokens=30)


@app.after_request
def add_compression_headers(response):
    if hasattr(g, "savings"):
        response.headers["X-TokenPak-Original-Tokens"] = str(g.before)
        response.headers["X-TokenPak-Compressed-Tokens"] = str(g.after)
        response.headers["X-TokenPak-Savings-Pct"] = str(g.savings)
    return response


@app.post("/v1/complete")
@compress_input("prompt")
def complete():
    return jsonify(prompt_tokens=g.after, prompt_preview=g.text[:150], savings_pct=g.savings)


@app.post("/v1/chat")
def chat():
    return jsonify(message_tokens=g.after, savings_pct=g.savings)


@app.post("/demo/compress")
@compress_input("text", min_tokens=0)
def demo_compress():
    return jsonify(
        original_tokens=g.before,
        compressed_tokens=g.after,
        savings_pct=g.savings,
        compressed=g.text,
    )


@app.get("/health")
def health():
    return jsonify(status="ok", compression="active")


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000)
