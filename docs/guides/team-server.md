# Team Server Deployment Guide

Run a shared TokenPak proxy for your whole team.

The shared server is under active development. **This guide describes a planned
architecture, not a shipped feature.** There is no team-server mode: what exists today is the
ordinary proxy, which you can bind to a non-loopback address and point several clients at.
Everything below about per-user attribution, team budget enforcement and the admin dashboard's
per-user breakdown is design, not behaviour you can rely on in this release.

---

## Overview

A TokenPak Team Server is a central proxy instance that:

- Routes all team member requests through a shared proxy
- Aggregates cost tracking across agents and users
- Enforces team-wide budget limits and routing policies
- Provides an admin dashboard with per-user and per-agent breakdowns

```
Agent A ─┐
Agent B ─┤→ TokenPak Team Server → Provider APIs
Agent C ─┘        ↓
                Admin Dashboard (web UI)
```

---

## Deployment Options

### Option 1: Bare Metal / VM

```bash
# Install on your server
pip install tokenpak

# Bind the proxy to a reachable address. There is no --team flag; the listen
# address comes from TOKENPAK_BIND_ADDRESS, and it defaults to 127.0.0.1.
# Exposing it beyond loopback puts your provider credentials behind whatever
# network controls you place in front of it — see Security below.
# Other computers need the token for each request, also for the dashboard.
# Without it the proxy refuses them (see configuration/proxy-auth.md).
export TOKENPAK_PROXY_AUTH_TOKEN="$(openssl rand -hex 32)"
# (`tokenpak serve` uses the address only in versions after 1.36.1.)
TOKENPAK_BIND_ADDRESS=0.0.0.0 python -m tokenpak.proxy.server
```

### Option 2: Docker

```dockerfile
FROM python:3.11-slim
RUN pip install tokenpak
EXPOSE 8766
ENV TOKENPAK_BIND_ADDRESS=0.0.0.0
CMD ["python", "-m", "tokenpak.proxy.server"]
```

```bash
docker build -t tokenpak:local .
docker run -d \
  -p 8766:8766 \
  -v ~/.tpk:/root/.tpk \
  -e TOKENPAK_MODE=hybrid \
  -e TOKENPAK_PROXY_AUTH_TOKEN \
  tokenpak:local
```

There is no ready image of TokenPak in a public registry.

### Option 3: Kubernetes

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: tokenpak
spec:
  replicas: 1
  selector:
    matchLabels:
      app: tokenpak
  template:
    metadata:
      labels:
        app: tokenpak
    spec:
      containers:
        - name: tokenpak
          image: your-registry.example.com/tokenpak:local
          ports:
            - containerPort: 8766
          env:
            - name: TOKENPAK_MODE
              value: hybrid
            - name: TOKENPAK_BIND_ADDRESS
              value: 0.0.0.0
            - name: TOKENPAK_PORT # else Kubernetes sets it to an address, for the Service below
              value: "8766"
            - name: TOKENPAK_ALLOWED_HOSTS
              value: tokenpak # the name of the Service below
            - name: TOKENPAK_PROXY_AUTH_TOKEN
              valueFrom:
                secretKeyRef: # kubectl create secret generic tokenpak --from-literal=token=...
                  name: tokenpak
                  key: token
          volumeMounts:
            - name: config
              mountPath: /root/.tokenpak
      volumes:
        - name: config
          persistentVolumeClaim:
            claimName: tokenpak-config
---
apiVersion: v1
kind: Service
metadata:
  name: tokenpak
spec:
  selector:
    app: tokenpak
  ports:
    - port: 8766
      targetPort: 8766
```

---

## Team Configuration

`~/.tpk/config.yaml` on the server (`tokenpak config path` shows the file in effect):

```yaml
port: 8766
mode: hybrid
```

The file does not change the address: set `TOKENPAK_BIND_ADDRESS=0.0.0.0`, as above.
`tokenpak config set <name> <value>` writes one setting, and `tokenpak config show`
shows all of them.

---

## Agent Onboarding

If the server's own host name is not the name that clients use, set
`TOKENPAK_ALLOWED_HOSTS` to that name on the server, for example
`TOKENPAK_ALLOWED_HOSTS=team-server`. Otherwise the proxy answers HTTP 403
`host_not_allowed`.

Each team member/agent points their LLM client at the team server:

```bash
# Claude Code
export ANTHROPIC_BASE_URL=http://team-server:8766

# Register this agent (optional, enables per-agent tracking)
tokenpak agent register "agent-alpha" --server http://team-server:8766
```

---

## Directive Cache

The team server caches common intelligence directives from upstream, reducing round trips:

```
Without cache: Agent → Team Server → Intelligence Server (every request)
With cache:    Agent → Team Server (cached, TTL 5min)
```

Configure:

```json
{
  "cache": {
    "directives_ttl_seconds": 300,
    "invalidate_on_recipe_update": true
  }
}
```

---

## Admin Dashboard

Access at `http://team-server:8767` (default dashboard port).

**Views available:**
- **Team Overview** — total spend, active agents, requests/hour
- **Per-Agent Breakdown** — cost and token usage per registered agent
- **Budget Status** — team and per-agent budget consumption
- **Active Sessions** — live request stream
- **Routing Rules** — current model routing config

---

## SSO / Auth (Planned)

The team server supports SAML and OIDC hooks for enterprise auth integration:

```json
{
  "auth": {
    "mode": "sso",
    "provider": "okta",
    "client_id": "your-client-id",
    "metadata_url": "https://your-org.okta.com/app/.../metadata"
  }
}
```

Fallback: API key auth when SSO is not configured.

---

## Telemetry Endpoints

Team telemetry is available via REST:

```bash
# Team-wide summary
curl -H "X-Admin-Token: your-token" http://team-server:8766/v1/telemetry/team

# Per-agent detail
curl -H "X-Admin-Token: your-token" http://team-server:8766/v1/telemetry/agents/agent-alpha
```

See [REST API Reference](../REST_API.md) for full details.

---

## Security Considerations

1. **Never expose port 8766 to the internet** without authentication
2. Use a reverse proxy (nginx, Caddy) with TLS if team members are remote
3. The admin token should be strong and rotated regularly
4. Agent API keys pass through to providers — the server never stores them

### Nginx Example

This configuration passes on the client's `Host`, so set
`TOKENPAK_ALLOWED_HOSTS=tokenpak.yourcompany.internal` on the server.

```nginx
server {
    listen 443 ssl;
    server_name tokenpak.yourcompany.internal;

    ssl_certificate     /etc/ssl/tokenpak.crt;
    ssl_certificate_key /etc/ssl/tokenpak.key;

    location / {
        # TokenPak sees a request of an nginx on the same computer as a local one, and such a
        # request needs no token. So nginx must check it. Each client sends this header.
        if ($http_x_tokenpak_auth != "YOUR_TOKEN") { return 401; }
        proxy_set_header X-TokenPak-Auth "";

        proxy_pass http://localhost:8766;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
    }
}
```
