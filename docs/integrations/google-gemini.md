# TokenPak + Google Gemini

Send your Gemini API requests through TokenPak to see their tokens in one ledger
with your other providers.

## Quick Setup

```bash
pip install tokenpak
tokenpak serve  # starts the proxy on localhost:8766
```

Then give your program the address of the proxy, and your own Gemini API key as before.

## Gemini CLI

```bash
export GEMINI_API_KEY="AIza..."
export GOOGLE_GEMINI_BASE_URL="http://localhost:8766"
gemini
```

`tokenpak gemini` sets the address for you.

## Google Gen AI SDK for Python

```python
from google import genai
from google.genai import types

client = genai.Client(
    api_key="AIza...",
    http_options=types.HttpOptions(base_url="http://localhost:8766"),
)
response = client.models.generate_content(
    model="gemini-2.5-flash",
    contents="Explain transformer attention in one paragraph.",
)
print(response.text)
```

## LiteLLM

The address needs `/v1beta` at the end:

```python
import litellm

response = litellm.completion(
    model="gemini/gemini-2.5-flash",
    messages=[{"role": "user", "content": "What is quantum entanglement?"}],
    api_key="AIza...",
    api_base="http://localhost:8766/v1beta",
)
print(response.choices[0].message.content)
```

## REST API

```bash
curl "http://localhost:8766/v1beta/models/gemini-2.5-flash:generateContent" \
  -H "x-goog-api-key: $GEMINI_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"contents": [{"parts": [{"text": "Explain attention in one paragraph."}]}]}'
```

Streams, files, cached contents, embeddings and `countTokens` use the same address.

## Your API Key

- The proxy forwards your key to Google and does not store it.
- Google also accepts the key in the address (`?key=...`). The proxy then sends it
  as the `x-goog-api-key` header, so that it is not in a database or a log.

## Verify It's Working

```bash
tokenpak status
```

## Troubleshooting

- **404 for each request** → Check the address. It is the proxy address alone for Gemini CLI
  and Google's SDK, and it ends with `/v1beta` for LiteLLM.
- **401 "Missing API credentials"** → The request has no key. Send it as `x-goog-api-key`.

See also: [Troubleshooting Guide](../troubleshooting.md) · [Error Reference](../errors.md)
