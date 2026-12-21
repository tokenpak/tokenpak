# TokenPak on a Server

[Deployment](../../DEPLOYMENT.md) has the steps for a service, a container and cloud platforms. This page has only what is different if clients on other computers use the proxy.

There is no ready container image and no Helm chart of TokenPak. Build the image from the source code. Do not use an image with the name TokenPak from a public registry: it is not from this project.

---

## 1. Open the proxy for other computers

```bash
pip install tokenpak

export TOKENPAK_PROXY_AUTH_TOKEN="$(openssl rand -hex 32)"
export TOKENPAK_BIND_ADDRESS=0.0.0.0
export TOKENPAK_ALLOWED_HOSTS=tokenpak.example.com
python -m tokenpak.proxy.server
```

`tokenpak serve` uses the address only in versions after 1.36.1.


- Without the token, the proxy refuses each request from another computer.
- The configuration file does not set the address. It has no setting for TLS either.
- [Proxy authentication](../../configuration/proxy-auth.md) shows what a client sends.

## 2. Put TLS in front of it

The proxy speaks HTTP without encryption. Let a reverse proxy such as nginx or Caddy do TLS, and block port 8766 for all other computers.

**If the reverse proxy runs on the same computer as TokenPak, it must check the token.** TokenPak sees each of its requests as a request from this computer, and these need no token. Without this check, everybody who can reach the reverse proxy can use TokenPak and see the dashboard. For nginx:

```nginx
location / {
    if ($http_x_tokenpak_auth != "YOUR_TOKEN") { return 401; }
    proxy_set_header X-TokenPak-Auth "";   # the token stays here
    proxy_set_header Host $host;
    proxy_pass http://127.0.0.1:8766;
    proxy_buffering off;
    proxy_read_timeout 600s;
}
```

Each client sends the header `X-TokenPak-Auth: YOUR_TOKEN`. For Claude Code, set `ANTHROPIC_CUSTOM_HEADERS="X-TokenPak-Auth: YOUR_TOKEN"`. Then TokenPak can stay on `127.0.0.1`, without `TOKENPAK_BIND_ADDRESS`.

## 3. Keep the data

Set `TOKENPAK_HOME` to a folder that stays, such as a volume. It has the records, the decisions of TokenPakGuard and your settings.

Use one proxy for one folder. Two containers with the same folder write to the same databases, and a network file system is not safe for SQLite.

## 4. Check it

```bash
curl http://localhost:8766/health   # the proxy answers
tokenpak status                     # requests and cost
tokenpak doctor                     # the installation
```

## 5. Back it up

```bash
sqlite3 "$TOKENPAK_HOME/monitor.db" ".backup /backup/monitor-$(date +%Y%m%d).db"
```

This saves the records of the requests. Save `config.yaml` too, and the other databases in the folder if you need them. A backup can hold keys (`credentials.toml`) and the text of requests (`spend_guard.db`).
