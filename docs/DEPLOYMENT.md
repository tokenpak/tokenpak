# TokenPak Deployment Guide

This guide covers production deployment of the TokenPak LLM proxy — from a single machine to load-balanced multi-instance setups.

> **Quick reference:** For basic local install, see the [Install Guide](install-guide.md).
> This guide focuses on hardened, production-grade deployments.

---

## System Requirements

### Minimum Hardware

| Resource | Minimum | Recommended |
|---|---|---|
| CPU | 1 core | 2+ cores |
| RAM | 256 MB | 512 MB–1 GB |
| Disk | 100 MB | 1 GB+ (telemetry DB + vault index) |
| Python | 3.11+ | 3.11+ |
| OS | Linux / macOS / Windows | Linux (Ubuntu 22.04 LTS+) |

RAM is low because TokenPak is a lightweight async proxy. The main consumer is the optional vault index — budget ~100 MB per 10,000 indexed files.

### Network Requirements

| Port | Protocol | Purpose | Required |
|---|---|---|---|
| `8766` | TCP | Proxy ingress (clients → TokenPak) | Yes |
| `8766/dashboard` | HTTP | Web dashboard | Optional |
| `443` | TCP (outbound) | LLM provider APIs | Yes |

**Firewall rules (ufw example):**

```bash
# Allow proxy port only from trusted IPs/networks
sudo ufw allow from 10.0.0.0/8 to any port 8766 proto tcp

# Deny public access to the proxy
sudo ufw deny 8766

# Outbound HTTPS must be allowed
sudo ufw allow out 443/tcp
```

> ⚠️ **Never expose port 8766 to the public internet.** The proxy forwards requests with your API keys. Treat it like a database port.

---

## Installation

### Option 1: pip (recommended)

```bash
pip install tokenpak

# With optional extras
pip install tokenpak tiktoken # accurate OpenAI-compatible token counting
pip install tokenpak[compression] # LLMLingua compression engine
```

### Option 2: From Source

```bash
git clone https://github.com/tokenpak/tokenpak
cd tokenpak
pip install -e .

# With extras
pip install -e ".[full]"
```

### Option 3: Docker

```bash
# Build from source. There is no ready image of TokenPak in a public registry.
git clone https://github.com/tokenpak/tokenpak
cd tokenpak
docker build -t tokenpak:local .
```

Run the container:

```bash
docker run -d \
 --name tokenpak \
 --restart unless-stopped \
 -p 127.0.0.1:8766:8766 \
 -e TOKENPAK_BIND_ADDRESS=0.0.0.0 \
 -e TOKENPAK_PROXY_AUTH_TOKEN="$(openssl rand -hex 32)" \
 -e TOKENPAK_HOME=/app/.tokenpak \
 -v tokenpak-data:/app/.tokenpak \
 tokenpak:local
```

For the proxy in the container, your computer is another computer. So it must listen on all addresses of the container, and each client must [send the token](configuration/proxy-auth.md). `docker exec tokenpak printenv TOKENPAK_PROXY_AUTH_TOKEN` shows it. Your client sends its own provider key.

> Binding to `127.0.0.1:8766` keeps the port local-only. Use a reverse proxy (nginx, Caddy) for external access, and [let it check the token](guides/enterprise/deployment.md#2-put-tls-in-front-of-it) if it runs on the same computer without a container.

### Verify Install

```bash
tokenpak --version
tokenpak doctor # checks Python version, deps, config
tokenpak status # verify proxy is reachable
```

### First measured receipt check

Before treating a local deployment as routing-and-accounting ready, run the
supported [three-command first-receipt path](first-receipt.md). It uses an
existing Codex OAuth login and the client's selected/default model. Provider
API keys and explicit model overrides are optional alternatives, not deployment
requirements. Real requests may count against a subscription or incur provider
charges.

```bash
python -m pip install tokenpak
tokenpak serve --profile aggressive --stats-footer  # terminal 1; leave running
tokenpak codex  # terminal 2; make a substantive request, then continue the topic
```

The proxy prints `⚡ TokenPak: 0 tokens saved` to its own standard error; it does
not inject the receipt into the provider response. The built-in Pak builder
preserves system, user, and assistant conversation content. With no other
request transform configured, the measured raw and sent counts are equal. This
receipt proves the request was routed and recorded without claiming compression
savings. Use `tokenpak compress` or companion `prune_context` for explicit
positive compression measurements; offline demo output remains a fixture.

---

## Configuration

### Config File

Default location: `~/.tpk/config.yaml`. `tokenpak config path` shows the file in effect.

```bash
tokenpak config init                 # writes the file with all settings and their default values
tokenpak config set port 9000        # writes one setting and keeps the rest of the file
tokenpak config show                 # shows the values in effect
tokenpak config validate             # finds wrong values and unknown names
```

```yaml
port: 8766
mode: hybrid
compression:
  enabled: true
  threshold_tokens: 1500
vault:
  index_path: ~/vault/.tokenpak
stats_footer: false
debug: false
```

The proxy listens on 127.0.0.1. Only the variable `TOKENPAK_BIND_ADDRESS` changes the
address; the file does not.

A `config.json` of an older version stays in effect until a command writes a
setting. The settings then move to `config.yaml`, and the old file stays as
`config.json.migrated`.

The `compression.enabled` / `TOKENPAK_COMPACT` setting is retained for
configuration compatibility but has no consumer in the default HTTP request
path. `compression.threshold_tokens` /
`TOKENPAK_COMPACT_THRESHOLD_TOKENS` is used only by integrations that
explicitly call `compact_request_body`; it does not activate proxy body
compaction.

### Environment Variables

All env vars override config file values. **Env vars take priority.**

| Variable | Default | Description |
|---|---|---|
| `TOKENPAK_PROXY_AUTH_TOKEN` | — | The token that clients on other computers send. Without it, the proxy refuses them |
| `TOKENPAK_PORT` | `8766` | Proxy listen port |
| `TOKENPAK_BIND_ADDRESS` | `127.0.0.1` | Bind address (`0.0.0.0` for all interfaces) |
| `TOKENPAK_ALLOWED_HOSTS` | — | Extra `Host` names that clients may use, such as the DNS name of a load balancer |
| `TOKENPAK_MODE` | `hybrid` | Policy mode for eligible request stages and explicit compaction callers: `strict`, `hybrid`, `aggressive` |
| `TOKENPAK_PROFILE` | saved profile, or `balanced` | Workflow profile: `minimal` (the same as `safe`), `safe`, `balanced`, `aggressive`, `agentic`, `transparent` |
| `TOKENPAK_COMPACT` | `1` | Legacy compatibility value; no default-HTTP effect |
| `TOKENPAK_COMPACT_THRESHOLD_TOKENS` | `1500` in `balanced` | Threshold for explicit `compact_request_body` callers only |
| `TOKENPAK_HOME` | `~/.tpk` | Folder of the ledger, the configuration file and all other data |
| `TOKENPAK_DB` | `monitor.db` in that folder | Path of a ledger that already exists. With any other path, TokenPak uses the default |
| `TOKENPAK_STATS_FOOTER` | `0` | Print per-request savings receipt to proxy stderr |
| `TOKENPAK_DEBUG` | `0` | Enable debug logging |
| `TOKENPAK_METRICS_ENABLED` | `0` | Opt-in anonymous usage metrics |

By default, the proxy does not use `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` or `GOOGLE_API_KEY`.
Your client uses them and sends its key with each request. A provider that you add yourself can
have its key in a variable of the proxy. With `TOKENPAK_CREDS_ROUTER_ENABLED=1`, each client that
can use the proxy can also use the keys in its environment.

### Security Best Practices for Secrets

The secret of the proxy is `TOKENPAK_PROXY_AUTH_TOKEN`. **Do not write it into a configuration file or into code.** Use one of these ways:

#### Option A: Environment file (recommended for systemd)

```bash
# Create protected env file
sudo mkdir -p /etc/tokenpak
sudo touch /etc/tokenpak/secrets.env
sudo chmod 600 /etc/tokenpak/secrets.env
sudo chown tokenpak:tokenpak /etc/tokenpak/secrets.env

# Add the token
echo "TOKENPAK_PROXY_AUTH_TOKEN=$(openssl rand -hex 32)" | sudo tee -a /etc/tokenpak/secrets.env > /dev/null
```

Reference in systemd: `EnvironmentFile=/etc/tokenpak/secrets.env`

#### Option B: Cloud secrets manager (production)

- **AWS:** Secrets Manager or Parameter Store
- **GCP:** Secret Manager
- **Azure:** Key Vault

Inject at runtime via your deployment tooling (e.g., `aws secretsmanager get-secret-value | jq -r ...`).

---

## Running as a Service

### systemd (Linux — recommended)

Create a dedicated user:

```bash
sudo useradd --system --no-create-home --shell /bin/false tokenpak
```

Create the service file at `/etc/systemd/system/tokenpak.service`:

```ini
[Unit]
Description=TokenPak LLM Proxy
Documentation=https://github.com/tokenpak/tokenpak
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=tokenpak
Group=tokenpak

# Load API keys from protected file
EnvironmentFile=/etc/tokenpak/secrets.env

# Request-policy profile
Environment=TOKENPAK_MODE=hybrid
Environment=PYTHONUNBUFFERED=1

# The ledger and all other data. ProtectHome hides the home folders.
# StateDirectory makes /var/lib/tokenpak and gives it to the user above.
Environment=TOKENPAK_HOME=/var/lib/tokenpak
StateDirectory=tokenpak

ExecStart=/usr/local/bin/tokenpak serve --port 8766
ExecReload=/bin/kill -HUP $MAINPID

Restart=on-failure
RestartSec=5s
StartLimitInterval=60s
StartLimitBurst=3

# Logging
StandardOutput=journal
StandardError=journal
SyslogIdentifier=tokenpak

# Security hardening
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true

[Install]
WantedBy=multi-user.target
```

Enable and start:

```bash
sudo systemctl daemon-reload
sudo systemctl enable tokenpak
sudo systemctl start tokenpak

# Verify
sudo systemctl status tokenpak
sudo journalctl -u tokenpak -f
```

#### Find out why a stop hangs (optional)

Use this only if the service sometimes does not stop. It changes nothing in TokenPak.
After a stop signal, these limits apply:

| Phase | Limit | What the journal shows without this setting |
|---|---|---|
| Wait for active requests | 30 seconds (`TOKENPAK_SHUTDOWN_TIMEOUT` or `--shutdown-timeout`) | `shutdown step 3/6` |
| The other shutdown steps | Normally short. The waits with a limit add up to 35 seconds. A blocked lock or disk has no limit | The last `shutdown step`, but no reason |
| Exit of Python | 10 seconds | `Timeout (0:00:10)!` and the stack of each thread, `status=1/FAILURE` |
| Last steps of that exit | 15 seconds, from the same start | `status=14/ALRM`, no stack |
| All together | `TimeoutStopSec` of systemd, often 90 seconds, on some systems less | `timed out. Killing.`, no stack |

If systemd kills the service, the reason is lost. The file below makes systemd send `SIGABRT`
first. Python then writes the stack of each thread to the journal and ends. A stack has file names,
line numbers and function names, but no request content. It needs systemd 246 or later
(`systemctl --version`).

The commands use `tokenpak-proxy`, the user service that the installer of TokenPak creates. The
system service in the example above is named `tokenpak`. If you made your own service, find its name:

```bash
systemctl --user list-unit-files '*tokenpak*'
systemctl list-unit-files '*tokenpak*'
```

Use your name in each command and in the folder name. Clients get no answer while it is stopped.
Stop it before you add the file, because a process that already runs does not have the new settings:

```bash
systemctl --user stop tokenpak-proxy
mkdir -p ~/.config/systemd/user/tokenpak-proxy.service.d
```

Save this as `~/.config/systemd/user/tokenpak-proxy.service.d/stop-diagnosis.conf`:

```ini
[Service]
# Python writes the stacks when it gets SIGABRT.
Environment=PYTHONFAULTHANDLER=1
# Longer than all limits of TokenPak together: the wait for active requests + 90 seconds.
# Add the seconds by which you raised TOKENPAK_POOL_CLOSE_TIMEOUT_SECS (default 1).
TimeoutStopSec=120
# Then SIGABRT, and SIGKILL only if the process is still there 10 seconds later.
TimeoutStopFailureMode=abort
TimeoutAbortSec=10
# No core dump: it would hold prompts and keys. Not 0, which Linux ignores
# when a program such as systemd-coredump collects the dumps.
LimitCORE=1
```

```bash
systemctl --user daemon-reload
systemctl --user start tokenpak-proxy
systemctl --user show tokenpak-proxy -p TimeoutStopUSec -p TimeoutStopFailureMode -p LimitCORE
```

After a stop that hung, read the journal:

```bash
journalctl --user -u tokenpak-proxy --since "15 min ago" --no-pager
```

Look for the last `shutdown step`, then `timed out. Aborting.`, `Fatal Python error: Aborted` and the
stacks. Python shows at most 100 threads, the newest first. The paths can contain your user name.
A hang in the last steps of the exit still shows only `status=14/ALRM`, because Python has already
turned the stack output off.

If you raise `TOKENPAK_SHUTDOWN_TIMEOUT` (or `--shutdown-timeout`) or
`TOKENPAK_POOL_CLOSE_TIMEOUT_SECS`, raise `TimeoutStopSec` by the same number of seconds.
When the computer shuts down, the user manager has a limit of its own and can end the service earlier.

To remove the setting:

```bash
systemctl --user stop tokenpak-proxy
rm ~/.config/systemd/user/tokenpak-proxy.service.d/stop-diagnosis.conf
systemctl --user daemon-reload
systemctl --user start tokenpak-proxy
```

For the system service `tokenpak`, use `sudo systemctl` and `sudo journalctl` without `--user`, that
name, and the folder `/etc/systemd/system/tokenpak.service.d` (`sudo` to write there).

### Docker Compose

`docker-compose.yml`:

```yaml
version: "3.9"

services:
 tokenpak:
 build: ./tokenpak # the source code
 image: tokenpak:local
 container_name: tokenpak
 restart: unless-stopped
 ports:
 - "127.0.0.1:8766:8766"
 environment:
 - TOKENPAK_MODE=hybrid
 - TOKENPAK_PORT=8766
 - TOKENPAK_HOME=/app/.tokenpak
 - TOKENPAK_BIND_ADDRESS=0.0.0.0
 env_file:
 - .env.secrets # TOKENPAK_PROXY_AUTH_TOKEN
 volumes:
 - tokenpak-data:/app/.tokenpak
 healthcheck:
 test: ["CMD", "tokenpak", "status"]
 interval: 30s
 timeout: 10s
 retries: 3
 start_period: 10s

 # Optional: nginx reverse proxy for TLS termination
 nginx:
 image: nginx:alpine
 restart: unless-stopped
 ports:
 - "443:443"
 volumes:
 - ./nginx.conf:/etc/nginx/conf.d/tokenpak.conf:ro
 - ./certs:/etc/nginx/certs:ro
 depends_on:
 - tokenpak

volumes:
 tokenpak-data:
```

`.env.secrets` (chmod 600, never commit):

```
TOKENPAK_PROXY_AUTH_TOKEN=...
```

Start:

```bash
docker compose up -d
docker compose logs -f tokenpak
```

### Monitoring & Logs

```bash
# systemd
sudo journalctl -u tokenpak -f
sudo journalctl -u tokenpak --since "1 hour ago"

# Docker
docker logs tokenpak -f

# CLI health check
tokenpak status
tokenpak status --full

# Cost tracking
tokenpak cost --local
tokenpak cost --week
tokenpak savings

# Dashboard
# http://localhost:8766/dashboard (runs alongside the proxy)
```

---

## Scaling

### Single Instance (default)

One proxy process can handle multiple requests concurrently. Measure latency and resource use under a representative workload before adding instances.

### Multi-Instance (load-balanced)

For high throughput, run multiple instances behind a load balancer.

**Requirements when load-balancing:**
- Replace SQLite telemetry with a shared database (see below)
- If the deployment injects provider API keys, all instances must receive the
  same key set. Client-owned OAuth/session traffic does not require server-side
  provider keys.
- Session stickiness is **not required** — TokenPak is stateless per-request

**nginx load balancer config:**

```nginx
upstream tokenpak {
 least_conn;
 server 10.0.1.10:8766;
 server 10.0.1.11:8766;
 server 10.0.1.12:8766;
 keepalive 32;
}

server {
 listen 443 ssl;
 server_name tokenpak.example;

 ssl_certificate /etc/nginx/certs/tokenpak.crt;
 ssl_certificate_key /etc/nginx/certs/tokenpak.key;

 location / {
 proxy_pass http://tokenpak;
 proxy_http_version 1.1;
 proxy_set_header Connection "";
 proxy_set_header Host $host;
 proxy_set_header X-Real-IP $remote_addr;
 proxy_read_timeout 120s;
 }
}
```

The instances are other computers than nginx, so they check the token of each request. If
one of them runs on the computer of nginx, see
[TokenPak on a server](guides/enterprise/deployment.md#2-put-tls-in-front-of-it).

This configuration passes on the client's `Host`. Set
`TOKENPAK_ALLOWED_HOSTS=tokenpak.example` on each TokenPak instance, or it
answers HTTP 403 `host_not_allowed`.

### More Than One Instance

Each instance keeps its own ledger in a local SQLite file (in `TOKENPAK_HOME`), its
own limits and its own dashboard. TokenPak has no shared database and no shared
cache, so it has no setting for a PostgreSQL or Redis address. Do not put the
SQLite file on a network drive.

Run only one TokenPak proxy per `TOKENPAK_HOME`. A second one on the same home reports
the open requests of the first as lost when it starts, and a request that is repeated
with the same plan ID may then be sent twice.

The cache of the provider works across instances: it depends on the request, not
on the proxy.

---

## Troubleshooting

### Proxy won't start

```bash
tokenpak doctor # auto-diagnoses common issues
tokenpak status # check if already running on that port
lsof -i :8766 # see what's using the port
```

Common fixes:
- **Port already in use:** `tokenpak serve --port 8767` or kill the conflicting process
- **Permission denied on port <1024:** Use ports ≥1024 or set `CAP_NET_BIND_SERVICE`
- **Python version too old:** `python --version` must be 3.11+

### `TOKENPAK_COMPACT` does not change proxy request bodies

This is expected. The default HTTP path does not call the legacy
`compact_request_body` helper, so `TOKENPAK_COMPACT`, `compression.enabled`,
and a lower `TOKENPAK_COMPACT_THRESHOLD_TOKENS` value do not activate body
compaction for `tokenpak serve`.

Use `tokenpak compress` for explicit, local compaction. Integrations that call
`compact_request_body` directly may use the threshold setting for that call.

### API key errors

```bash
# Does the client have its key? The proxy does not add one.
test -n "$ANTHROPIC_API_KEY" && echo "set"

# Test provider connectivity directly
curl https://api.anthropic.com/v1/models \
 -H "x-api-key: $ANTHROPIC_API_KEY" \
 -H "anthropic-version: 2023-06-01"
```

### High latency

```bash
# Enable debug mode to see timing breakdown
TOKENPAK_DEBUG=1 tokenpak serve

# Benchmark the configured request path
tokenpak benchmark --samples 10
```

The default HTTP path does not incur legacy `compact_request_body` work. If an
integration explicitly invokes that helper, benchmark the integration's full
request path and compare with the helper disabled there.

### Debug mode

```bash
TOKENPAK_DEBUG=1 tokenpak serve 2>&1 | tee /tmp/tokenpak-debug.log
```

Debug output shows request routing, observed token counts, provider response
times, and cache hits or misses.

### Performance tuning

Measure the same workload before and after a change. Record response time,
error counts and resource usage. Check local spend with `tokenpak cost --local`.
Keep a copy of the working configuration so you can undo the change.

---

## Example Deployments

### Local (Single Machine)

Best for: Solo developer, personal use, testing.

```bash
# Install
pip install tokenpak tiktoken

# Set the API keys for your client
echo 'export ANTHROPIC_API_KEY="sk-ant-..."' >> ~/.bashrc
echo 'export OPENAI_API_KEY="sk-..."' >> ~/.bashrc
source ~/.bashrc

# Start proxy
tokenpak serve --port 8766

# Point Claude Code at proxy
export ANTHROPIC_BASE_URL=http://localhost:8766

# View dashboard
open http://localhost:8766/dashboard
```

For persistence, install the user-level systemd service:

```bash
# (See Running as a Service → systemd, using --user variant)
systemctl --user enable tokenpak
systemctl --user start tokenpak
```

---

### AWS (EC2 + ALB)

Best for: Team use, high availability.

**Architecture:**
```
Internet → ALB (HTTPS:443) → EC2 Auto Scaling Group (tokenpak:8766)
 ↓
 Local disk (SQLite ledger of each instance)
```

**Step-by-step:**

1. **Launch EC2 instance** (t3.small minimum, t3.medium recommended)
 - AMI: Ubuntu 22.04 LTS
 - Security group: allow port 8766 from ALB security group only

2. **Install TokenPak:**
 ```bash
 sudo apt update && sudo apt install -y python3.11 python3.11-pip
 pip3 install tokenpak
 ```

3. **Store secrets in AWS Secrets Manager:**
 ```bash
 aws secretsmanager create-secret \
 --name tokenpak/proxy \
 --secret-string "{\"TOKENPAK_PROXY_AUTH_TOKEN\":\"$(openssl rand -hex 32)\"}"
 ```

 Retrieve at startup (in `/etc/tokenpak/secrets.env`):
 ```bash
 aws secretsmanager get-secret-value \
 --secret-id tokenpak/proxy \
 --query SecretString --output text \
 | jq -r 'to_entries[] | "\(.key)=\(.value)"' \
 > /etc/tokenpak/secrets.env
 chmod 600 /etc/tokenpak/secrets.env
 ```

4. **Set up systemd service** (see Running as a Service section above) with `TOKENPAK_BIND_ADDRESS=0.0.0.0` and `TOKENPAK_ALLOWED_HOSTS=<the name that clients use>`. In version 1.36.1 and older, `tokenpak serve` ignores the address: there, use `/usr/bin/python3 -m tokenpak.proxy.server` in `ExecStart`, with the Python that has TokenPak

5. **Create ALB:**
 - Target group: HTTP, port 8766, health check path `/health`, success codes `200,401` (the health check cannot send the token)
 - Listener: HTTPS:443 → target group
 - SSL cert via AWS ACM

6. **Auto Scaling Group** with the EC2 as launch template; scale on CPU > 60%.

**Estimated cost:** ~$30–60/month (t3.small × 2 + one ALB).

---

### GCP (Cloud Run)

Best for: Serverless, pay-per-request, zero ops.

**Architecture:**
```
Clients → Cloud Run (tokenpak, auto-scales 0→N)
 ↓
 Provider APIs
```

**Step-by-step:**

1. **Build and push image:**
 ```bash
 git clone https://github.com/tokenpak/tokenpak
 cd tokenpak
 gcloud builds submit --tag gcr.io/YOUR_PROJECT/tokenpak
 ```

2. **Store secrets in Secret Manager:**
 ```bash
 openssl rand -hex 32 | tr -d '\n' | gcloud secrets create tokenpak-token --data-file=-
 ```

3. **Deploy to Cloud Run:**
 ```bash
 gcloud run deploy tokenpak \
 --image gcr.io/YOUR_PROJECT/tokenpak \
 --platform managed \
 --region us-central1 \
 --port 8766 \
 --no-allow-unauthenticated \
 --set-secrets "TOKENPAK_PROXY_AUTH_TOKEN=tokenpak-token:latest" \
 --set-env-vars "TOKENPAK_MODE=hybrid,TOKENPAK_BIND_ADDRESS=0.0.0.0" \
 --min-instances 1 \
 --max-instances 10 \
 --memory 512Mi \
 --cpu 1
 ```

4. **Restrict access:**
 ```bash
 # Allow only your VPC or specific service accounts
 gcloud run services add-iam-policy-binding tokenpak \
 --member="serviceAccount:your-sa@project.iam.gserviceaccount.com" \
 --role="roles/run.invoker"
 ```

5. Set `TOKENPAK_ALLOWED_HOSTS` to the host name of the Cloud Run URL.

6. Point clients at the Cloud Run URL. They send two sign-ins: `X-Serverless-Authorization: Bearer $(gcloud auth print-identity-token)` for Cloud Run, and `Authorization: Bearer <TOKENPAK_PROXY_AUTH_TOKEN>` for TokenPak.

**Estimated cost:** ~$5–20/month at moderate usage (Cloud Run is billed per-request).

---

### Azure (Container Apps)

Best for: Teams already on Azure, enterprise compliance requirements.

**Architecture:**
```
Clients → Azure Container Apps (tokenpak, auto-scale)
 ↓
 Provider APIs
```

**Step-by-step:**

0. **Build the image and put it into your own registry:**
 ```bash
 git clone https://github.com/tokenpak/tokenpak
 az acr build --registry YOUR_REGISTRY --image tokenpak:local tokenpak
 ```

1. **Store secrets in Key Vault:**
 ```bash
 az keyvault secret set --vault-name mykeyvault --name tokenpak-token --value "$(openssl rand -hex 32)"
 ```

2. **Create Container Apps environment:**
 ```bash
 az containerapp env create \
 --name tokenpak-env \
 --resource-group myRG \
 --location eastus
 ```

3. **Deploy:**
 ```bash
 az containerapp create \
 --name tokenpak \
 --resource-group myRG \
 --environment tokenpak-env \
 --image YOUR_REGISTRY.azurecr.io/tokenpak:local \
 --target-port 8766 \
 --ingress internal \
 --min-replicas 1 \
 --max-replicas 10 \
 --secrets \
 "tokenpak-token=keyvaultref:https://mykeyvault.vault.azure.net/secrets/tokenpak-token,identityref:system" \
 --env-vars \
 "TOKENPAK_PROXY_AUTH_TOKEN=secretref:tokenpak-token" \
 "TOKENPAK_MODE=hybrid" \
 "TOKENPAK_BIND_ADDRESS=0.0.0.0"
 ```

4. Restrict ingress to your VNet or specific IP ranges. Set `TOKENPAK_ALLOWED_HOSTS` to the host name of the app.

**Estimated cost:** ~$15–40/month (Container Apps consumption plan scales to zero when idle).

---

## Upgrading

```bash
pip install --upgrade tokenpak

# Verify
tokenpak doctor
tokenpak status
```

If running as a service:

```bash
pip install --upgrade tokenpak
sudo systemctl restart tokenpak # or: docker compose pull && docker compose up -d
```

---

## Uninstall

Check every account using the proxy. Record client routes, custom gateways
and permission choices, then close the clients. A soft uninstall can stop a
managed proxy. First move any other dependent clients to their intended
endpoints and verify that they work. Keep the package available for recovery.

The following example assumes one account, a system service named `tokenpak`
and a pip installation. Adapt it to your actual service and installation.
Use the same account and Python environment that installed the package.
Review each step before proceeding.

```bash
(
  set -e
  tokenpak uninstall --soft --dry-run
  read -r -p "Type unroute to undo managed client settings " choice
  [ "$choice" = unroute ] || exit 1
  tokenpak uninstall --soft

  # Check every affected client, including Aider and Continue.
  # Compare unresolved settings with a known pre-install backup.
  # Stop here if a client still depends on the proxy or recovery failed.
  read -r -p "Type verified after checking all client routes " choice
  [ "$choice" = verified ] || exit 1
  sudo systemctl stop tokenpak
  sudo systemctl disable tokenpak
  python -m pip uninstall tokenpak
)
```

Data retention is a separate decision. Check `TOKENPAK_HOME`, the current
`~/.tpk` home, any older `~/.tokenpak` home and any separate database paths.
Review retained records and backups before deciding which files to remove.

---

## See Also

- [Troubleshooting](troubleshooting.md) — FAQ, common errors, performance tuning
- [ARCHITECTURE.md](architecture.md) — internals and design decisions
- [API Reference](API_REFERENCE.md) — proxy API reference
- [Team Server Setup](guides/team-server.md) — shared team proxy setup
