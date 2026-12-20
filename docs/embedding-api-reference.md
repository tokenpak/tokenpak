# Embedding Requests

The proxy forwards `POST /v1/embeddings` to one provider and returns its answer
unchanged. It does not change the model or use a second provider after an error.

---

## Which Provider

| Request | Goes to |
|---------|---------|
| `Authorization: Bearer <OpenAI key>` | `https://api.openai.com/v1/embeddings` |
| The `Host` header or the full URL names a custom provider from your configuration | The address of that provider |

The key comes from the client. For a custom provider with `api_key_env`, the
proxy adds the key of that variable when the client sends none.

---

## Example

```bash
curl http://localhost:8766/v1/embeddings \
 -H "Authorization: Bearer $OPENAI_API_KEY" \
 -H "Content-Type: application/json" \
 -d '{"input": ["First document", "Second document"], "model": "text-embedding-3-small"}'
```

The fields of the request and of the answer are those of the provider. An error
of the provider comes back with its own status code and text.
