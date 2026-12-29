# TokenPak Docker Deployment Guide

Complete guide for deploying TokenPak proxy using Docker and Docker Compose.

## Quick Start

### Build the Image

```bash
docker build -t tokenpak .
```

### Run a Single Container

```bash
# For the proxy in the container, your computer is another computer. So it must listen on all
# addresses of the container, and each client must send the token.
export TOKENPAK_PROXY_AUTH_TOKEN="$(openssl rand -hex 32)"

docker run -p 127.0.0.1:8766:8766 \
 -e TOKENPAK_BIND_ADDRESS=0.0.0.0 \
 -e TOKENPAK_PROXY_AUTH_TOKEN \
 tokenpak
```

[Proxy authentication](configuration/proxy-auth.md) shows how a client sends the token.
Add more options to this command, such as `-e TOKENPAK_LOG_LEVEL=debug` or the
configuration file (see [Config Volume](#config-volume)). Keep the address and the token.

### Docker Compose (Recommended)

```bash
# Copy environment file, and put a token into it
cp .env.example .env
echo "TOKENPAK_PROXY_AUTH_TOKEN=$(openssl rand -hex 32)" >> .env

# (Optional) Provide a custom config at config/config.yaml — Compose mounts it
# to /app/config/config.yaml. Omit it to run with built-in defaults.

# Start services
docker-compose up -d

# Check status
docker-compose ps

# View logs
docker-compose logs -f tokenpak

# Stop services
docker-compose down
```

## Build Instructions

### Standard Build

```bash
docker build -t tokenpak:latest .
docker build -t tokenpak:v1.0.0 . # With version tag
```

### Build with Custom Base Image

```bash
docker build --build-arg BASE_IMAGE=python:3.12-slim -t tokenpak .
```

### Check Image Size

```bash
docker images tokenpak
# Expected: <500MB
```

## Configuration

### Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `TOKENPAK_BIND_ADDRESS` | 127.0.0.1 | Set it to `0.0.0.0` in a container. The Compose file does this |
| `TOKENPAK_PROXY_AUTH_TOKEN` | (none) | The token that clients send. Without it, the proxy in a container refuses them |
| `TOKENPAK_PORT` | 8766 | Port to listen on. With Docker Compose: the port on your computer |
| `TOKENPAK_LOG_LEVEL` | info | Log level: debug, info, warn, error |
| `TOKENPAK_ALLOWED_HOSTS` | (none) | Extra names that clients may use to reach the proxy, such as `tokenpak,host.docker.internal` |

Docker Compose passes on only the variables that `docker-compose.yml` lists. To use another
one, add it there under `environment:`.

### Config Volume

Mount configuration at container startup:

```bash
# Using docker run
docker run -p 127.0.0.1:8766:8766 \
 -e TOKENPAK_BIND_ADDRESS=0.0.0.0 -e TOKENPAK_PROXY_AUTH_TOKEN \
 -e TOKENPAK_CONFIG=/app/config/config.yaml \
 -v $(pwd)/config/config.yaml:/app/config/config.yaml:ro tokenpak

# Using docker-compose (automatic)
docker-compose up
```

### .env File

```bash
# .env
TOKENPAK_PROXY_AUTH_TOKEN=<a long random value>
TOKENPAK_PORT=8766
TOKENPAK_LOG_LEVEL=info
```

## Volume Management

### Logs Volume

Persistent log storage (created by docker-compose):

```bash
# View logs from host
docker-compose exec tokenpak tail -f /logs/proxy-2026-03-10.log

# Mount custom path
volumes:
 - /var/log/tokenpak:/logs
```

### Cache Volume

Optional cache persistence:

```yaml
volumes:
 tokenpak-cache:
 driver: local
```

### Config Volume (Development)

For live config updates during development:

```bash
docker run -p 127.0.0.1:8766:8766 \
 -e TOKENPAK_BIND_ADDRESS=0.0.0.0 -e TOKENPAK_PROXY_AUTH_TOKEN \
 -e TOKENPAK_CONFIG=/app/config/config.yaml \
 -v $(pwd)/config:/app/config:ro tokenpak
```

## Running Behind Nginx

### Nginx Reverse Proxy Setup

TokenPak answers HTTP 403 `host_not_allowed` when the `Host` is a name that it
does not know. This configuration passes on the client's `Host`, so start
TokenPak with `TOKENPAK_ALLOWED_HOSTS=api.example.com`.

For TokenPak in the container, nginx on your computer is another computer. So TokenPak checks
the token: each client sends `Authorization: Bearer <token>`, and nginx passes it on.

If TokenPak runs without a container on the computer of nginx, it checks **no** token. Then
nginx must do it: [this example](guides/enterprise/deployment.md#2-put-tls-in-front-of-it)
shows how.

```nginx
upstream tokenpak {
 server localhost:8766;
}

server {
 listen 80;
 server_name api.example.com;

 location / {
 proxy_pass http://tokenpak;
 proxy_set_header Host $host;
 proxy_set_header X-Real-IP $remote_addr;
 proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
 proxy_set_header X-Forwarded-Proto $scheme;

 # Timeout settings
 proxy_connect_timeout 30s;
 proxy_send_timeout 30s;
 proxy_read_timeout 30s;
 }
}
```

Use TLS (`listen 443 ssl`) if clients are on other computers. Without it, everybody in the
network can read the token.

### Docker Compose with Nginx

Here nginx is in another container. TokenPak checks the token in the same way.

```yaml
services:
 nginx:
 image: nginx:alpine
 ports:
 - "80:80"
 - "443:443"
 volumes:
 - ./nginx.conf:/etc/nginx/nginx.conf:ro
 - ./ssl:/etc/nginx/ssl:ro
 depends_on:
 - tokenpak
 networks:
 - tokenpak-network

 tokenpak:
 # ... existing config
 networks:
 - tokenpak-network
```

## Health Checks

### Docker Health Check

Built-in health check via `/health` endpoint:

```bash
# Check health status
docker inspect tokenpak | grep -A 10 "Health"

# Manual health check
curl http://localhost:8766/health
```

### Health Check Response

The answer has more fields than this example shows. `...` marks the fields that are left out.

```text
{
  "status": "ok",
  "version": "1.39.0",
  "uptime_seconds": 3600,
  "requests_total": 42,
  "requests_errors": 0,
  "is_degraded": false,
  "is_shutting_down": false,
  "in_flight_requests": 0,
  ...
}
```

`status` is `ok`, `degraded` or `shutting_down`. The HTTP status is 200 for each of the three.

### Kubernetes Liveness Probe

Use a TCP liveness probe so Kubernetes keeps the proxy running while it is
listening.
Use an HTTP readiness probe on `/ready` so Kubernetes can take the unhealthy
proxy out of Service traffic while it recovers. Do not use `/health` for this:
for most problems it answers HTTP 200 and names the problem in `status`. The probe comes from outside the container, so set
`TOKENPAK_PROXY_AUTH_TOKEN` and send the same value.

```yaml
livenessProbe:
  tcpSocket:
    port: 8766
  initialDelaySeconds: 40
  periodSeconds: 30
  timeoutSeconds: 10
  failureThreshold: 3
readinessProbe:
  httpGet:
    path: /ready
    port: 8766
    httpHeaders:
      - name: Authorization
        value: Bearer <TOKENPAK_PROXY_AUTH_TOKEN>
  periodSeconds: 10
  timeoutSeconds: 5
  failureThreshold: 2
```

## Redis for Your Own Programs

TokenPak does not use Redis: it has no setting for a Redis address. The Compose
file can start a Redis service for your own programs:

```bash
docker compose --profile with-cache up -d
```

## Troubleshooting

### Container Won't Start

```bash
# Check logs
docker-compose logs tokenpak

# Common issues:
# - Port already in use: change TOKENPAK_PORT in .env
# - Custom config not applied: ensure config/config.yaml exists (Compose mounts it; omit for defaults)
# - Permission denied: check volume mount permissions
```

### Health Check Failing

```bash
# Debug health endpoint
docker exec tokenpak curl -v http://localhost:8766/health

# Check logs for errors
docker-compose logs tokenpak | grep -i error

# Increase health check start period if startup is slow
healthcheck:
 start_period: 60s # Increase from 40s
```

### High Memory Usage

```bash
# Check resource usage
docker stats tokenpak

# Limit memory
docker run -m 512m tokenpak

# Or in docker-compose
deploy:
 resources:
 limits:
 memory: 512M
```

### Logs Not Persisting

```bash
# Check volume mount
docker inspect tokenpak | grep -A 20 Mounts

# Verify logs directory exists
docker exec tokenpak ls -la /logs

# Create directory if missing
docker exec tokenpak mkdir -p /logs
```

## Cloud Deployment

### GCP Cloud Run

```bash
# Build and push to GCP Registry
docker build -t gcr.io/PROJECT_ID/tokenpak .
docker push gcr.io/PROJECT_ID/tokenpak

# Deploy to Cloud Run
gcloud run deploy tokenpak \
 --image gcr.io/PROJECT_ID/tokenpak \
 --port 8766 \
 --memory 512Mi \
 --timeout 600 \
 --no-allow-unauthenticated \
 --set-secrets "TOKENPAK_PROXY_AUTH_TOKEN=tokenpak-token:latest" \
 --set-env-vars "TOKENPAK_BIND_ADDRESS=0.0.0.0"
```

[Deployment](DEPLOYMENT.md#gcp-cloud-run) has the other steps.

### AWS ECS

```bash
# Push to ECR
aws ecr get-login-password --region us-east-1 | docker login --username AWS --password-stdin 123456789.dkr.ecr.us-east-1.amazonaws.com

docker build -t tokenpak .
docker tag tokenpak:latest 123456789.dkr.ecr.us-east-1.amazonaws.com/tokenpak:latest
docker push 123456789.dkr.ecr.us-east-1.amazonaws.com/tokenpak:latest

# Create ECS task definition + service
# (See AWS documentation for details)
```

### Azure Container Instances

```bash
# Push to Azure Container Registry
az acr build --registry myregistry --image tokenpak:latest .

# Deploy
az container create \
 --resource-group mygroup \
 --name tokenpak \
 --image myregistry.azurecr.io/tokenpak:latest \
 --ports 8766 \
 --memory 0.5 \
 --environment-variables TOKENPAK_BIND_ADDRESS=0.0.0.0 \
 --secure-environment-variables TOKENPAK_PROXY_AUTH_TOKEN="$TOKENPAK_PROXY_AUTH_TOKEN"
```

## Production Checklist

- [ ] Dockerfile built successfully (<500MB)
- [ ] Health check responding (curl /health)
- [ ] Logging enabled (`TOKENPAK_LOG_LEVEL=info`)
- [ ] Config volume mounted (read-only)
- [ ] Logs volume mounted (persistent)
- [ ] Non-root user running (tokenpak:tokenpak)
- [ ] Resource limits set (CPU, memory)
- [ ] `TOKENPAK_PROXY_AUTH_TOKEN` set, and a request without it gets HTTP 401
- [ ] Reverse proxy configured (Nginx/HAProxy)
- [ ] TLS/SSL enabled (for production)
- [ ] Log aggregation configured (e.g., ELK, Datadog)
- [ ] Monitoring alerts set up
- [ ] Backup strategy for logs + cache

## Performance Tuning

### Resource Allocation

```yaml
deploy:
 resources:
 limits:
 cpus: '2'
 memory: 1G
 reservations:
 cpus: '1'
 memory: 512M
```

### Log Rotation

```yaml
logging:
 driver: "json-file"
 options:
 max-size: "10m" # Rotate at 10MB
 max-file: "3" # Keep 3 files
```

### Connection Pool

```bash
docker run -p 127.0.0.1:8766:8766 \
 -e TOKENPAK_BIND_ADDRESS=0.0.0.0 -e TOKENPAK_PROXY_AUTH_TOKEN \
 -e TOKENPAK_POOL_MAX_CONNECTIONS=40 \
 -e TOKENPAK_POOL_MAX_KEEPALIVE=20 \
 tokenpak
```

## Security Best Practices

- ✅ Non-root user (UID 1000)
- ✅ No secrets in Dockerfile
- ✅ Environment variables for configuration
- ✅ Read-only filesystem for code
- ✅ Resource limits enforced
- ✅ Health checks enabled
- ✅ Logging enabled for audit trail
- ⚠️ TLS and the check of the token in a reverse proxy are your own steps (see above)

## Monitoring

### Prometheus Metrics

```yaml
volumes:
 - /etc/prometheus/prometheus.yml:/etc/prometheus/prometheus.yml:ro

# In prometheus.yml
scrape_configs:
 - job_name: 'tokenpak'
 static_configs:
 - targets: ['localhost:8766']
```

### Container Logs

```bash
# View logs
docker-compose logs -f tokenpak

# Export logs
docker-compose logs tokenpak > logs.txt

# Filter by timestamp
docker-compose logs --since 2026-03-10 tokenpak
```

---

For more information, see:
- [DEPLOYMENT.md](DEPLOYMENT.md) — System setup guide
- [LOGGING.md](LOGGING.md) — Logging configuration
- [Docker documentation](https://docs.docker.com/)
