# TokenPak Security Architecture

TokenPak is a proxy on your own computer, between your client and the provider. This page names its controls and its limits.

```
Client → [Is this client allowed?] → [Secret scan] → [TokenPakGuard] → Provider
                                                            ↓
                                                Records on your computer
```

---

## Who can use the proxy

- The proxy listens on `127.0.0.1`. Only `TOKENPAK_BIND_ADDRESS` changes the address.
- Programs on the same computer need no token. **This is also true for a reverse proxy on the same computer, and so for each client that uses it.** Such a reverse proxy must check the clients itself: see [TokenPak on a server](deployment.md#2-put-tls-in-front-of-it).
- Other computers need `TOKENPAK_PROXY_AUTH_TOKEN`. Without it, the proxy refuses them. All clients use the same token: there are no accounts, no roles and no single sign-on. See [proxy authentication](../../configuration/proxy-auth.md).
- The proxy refuses requests for a host name that it does not know (`TOKENPAK_ALLOWED_HOSTS`).

## Keys

- Your client sends its provider key with each request, and the proxy passes it on. By default, the proxy uses `ANTHROPIC_API_KEY` and `OPENAI_API_KEY` from its own environment for no request of a client. It can use them to ask the provider for its list of models (`TOKENPAK_MODEL_DISCOVERY=0` switches this off).
- TokenPak can use the sign-in of Codex. With `TOKENPAK_CREDS_ROUTER_ENABLED=1` it can also use the sign-in of Claude Code and the keys in its environment, and each client that can use the proxy can then ask for them with the header `X-Tokenpak-Credential`. A provider in your configuration file can have a key in a variable.
- The proxy does not write the key to its records. Held requests are stored without their key. `tokenpak creds add` is different: it saves the key that you give it as normal text in `credentials.toml`, which only you, the system and an administrator can read. On Windows, a file of an earlier version gets these access rights when you add or remove a key the next time. If Windows cannot set them, for example on a disk without access rights, the file has the rights of its folder. `tokenpak creds doctor` reports a file that others can read.
- If the proxy checks the token of a client, it removes the token before the request goes out. It does not check clients on the same computer, so do not send the token from there: it can reach the provider.

## Content of requests

- The secret scan looks for keys, tokens, US social security numbers and some forms of US phone numbers. `TOKENPAK_DLP_MODE`, or `security.dlp_mode` in the configuration file, says what happens to a finding:
  - `block-keys` (the default) refuses a request with a complete key of a known format (Anthropic, OpenAI, OpenRouter, AWS, GitHub, GitLab, Google, Slack, Stripe, SendGrid, npm, PyPI, Hugging Face, DigitalOcean, xAI, Groq) or with a private key block. **Everything else only gives a warning in the log, and the scan permits the request:** passwords, bearer tokens, JSON web tokens, a value after a name such as `api_key=`, social security numbers and phone numbers. The two example values that AWS publishes in its documentation also only give a warning.
  - `block` refuses a request with any finding. Choose it if personal data and passwords must not leave: set `TOKENPAK_DLP_MODE=block` for the proxy and restart it, or run `tokenpak config set security.dlp_mode block`.
  - `redact` replaces secrets before the request goes out.
  - `warn` only writes a warning to the log.
- A refused request gets the answer 403 with the names of the rules, never the secret. Nothing is sent. The text stays in your conversation, so remove it (rewind or edit the message) or start a new conversation. An unknown mode and an empty value (`TOKENPAK_DLP_MODE=`, or `dlp_mode:` without a value in the file) are refused before a request is sent.
- Some requests carry a key on purpose, so that the provider can sign in to an MCP server for you. In `block-keys`, a key in the fields `authorization_token`, `authorization` and `headers` of an entry in `mcp_servers` or `tools` with the type `url` or `mcp` only gives a warning, which names the field. The same key at any other place in the request is refused, and so is a key in a body that is not one valid JSON object. `block` refuses a key in these fields too.
- The mode `redact` also replaces e-mail addresses; in the other modes this needs `TOKENPAK_DLP_PII_EMAIL=1`. The scan does not find everything, and it does not look into connections that a client opens with `CONNECT`.
- The scan reads each model request: messages, chat completions, responses and `generateContent`. It also reads the text that other requests send, such as embeddings, token counts, files and batches, up to 8 MiB. It decodes a JSON body in UTF-16 or UTF-32.
- The scan does not read these bodies of other requests, and they go out as they are in each mode: a body of more than 8 MiB (the log says so), and a binary file. Binary is each body that is not UTF-8 text or has a zero byte, also a form with an image. The scan does not decode Base64, archives or PDF files.
- `redact` does not change each request. If TokenPak must not change the request (for example, with a Claude subscription), or if another request is not one JSON object (JSONL, a form, a text file), it refuses a request with a secret, an e-mail address or a phone number. The answer names the reason. Remove the text, or set `TOKENPAK_DLP_MODE=warn`.
- `redact` reads each JSON value alone. So it does not find a password only by the name of its field: `{"password": "..."}` goes out, unless the value has the form of a known key. Inside a text, for example in the arguments of an OpenAI tool call, it finds the name too. `block` refuses it. `redact` also keeps thinking blocks, `encrypted_content` and the sign-in of an MCP server, because the provider needs them. A secret that is split over several strings is not found.
- In the mode `warn`, a request that TokenPakGuard holds is stored with its secrets. In the mode `block-keys`, the same is true for what only gives a warning. In the mode `redact`, the scan replaces them before the request is held, and in the mode `block` it refuses the request.
- TokenPak stores the text of some requests: held ones until you answer or the hold ends, and parts of the sessions that you start with `tokenpak`. It keeps no text of a failed request; earlier versions did. [The compliance page](compliance-mapping.md) has the list.

## Records

- `monitor.db` and `spend_guard.db` are SQLite files in the TokenPak home, unless a setting gives another place. On Linux and macOS, TokenPak makes this folder readable only for your user account.
- They are records for you and no proof for others: each person who can write to the files can change them.
- They are not encrypted. Use the encryption of your disk.

## Connections

- To the provider: HTTPS.
- From the client to the proxy: HTTP without encryption. If clients are on other computers, put a reverse proxy with TLS in front of it.

```
# Inbound
ALLOW  TCP 443   from your clients      # the reverse proxy
DENY   TCP 8766  from other computers   # the proxy itself

# Outbound
ALLOW  TCP 443   to your providers
```

---

## If a key leaks

1. Make the key invalid at the provider. A change only in TokenPak does not help.
2. If the proxy token leaks, set a new `TOKENPAK_PROXY_AUTH_TOKEN` and restart the proxy.
3. Look at `tokenpak last --limit 100` and at the usage page of your provider for requests that are not yours.
4. Set the new key in your client.

## Weaknesses in TokenPak

`SECURITY.md` in the repository says how to report a weakness. `tokenpak update` installs the latest version.
