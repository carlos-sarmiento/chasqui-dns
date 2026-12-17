# ChasquiDNS

> DNS record synchronization for Docker infrastructure.
> Named after the Inca relay-runners who carried messages across the empire.

## Architecture

```text
┌─────────────┐  ┌─────────────┐  ┌─────────────┐
│    HostA    │  │    HostB    │  │    HostC    │
│  (sidecar)  │  │  (sidecar)  │  │  (sidecar)  │
│             │  │             │  │             │
│ Docker sock │  │ Docker sock │  │ Docker sock │
└──────┬──────┘  └──────┬──────┘  └──────┬──────┘
       │                │                │
       └─────────── HTTP/REST ───────────┘
                        │
              ┌─────────▼──────────┐
              │  ChasquiDNS Server │
              │                    │
              │  Record Store      │
              │  Plugin System     │
              │  ├─ DNS Server     │
              │  ├─ Zone File      │
              │  └─ Print Labels   │
              │  Web UI            │
              └────────────────────┘
```

## How It Works

**Sidecar** runs on each Docker host:

- Watches the Docker socket for containers with `dns-sync.*` labels
- Monitors config file for static DNS records
- Reports full record set to server(s) via HTTP on every change + periodic heartbeat
- Exits with status 1 when no server acknowledges a report for
  `report_ack_timeout` seconds, so its restart policy restarts it with fresh
  networking

**Server** aggregates and serves:

- Receives reports from sidecars
- Runs plugins (DNS server, zone file writer, label dumper)
- Serves a web dashboard showing all records and sidecar health
- Tracks sidecar staleness (stale after 90s, removed after 300s)

## Docker Labels

Add these labels to your containers:

```yaml
labels:
  dns-sync.enable: "true"
  dns-sync.domains: "myapp.example.com,api.example.com"
  dns-sync.description: "My Application"
  dns-sync.service_name: "myapp"        # optional
  dns-sync.dnsserver.domains: "..."     # plugin-specific override
  dns-sync.dnsserver.register: "false"  # opt out of DNS server
```

Only **running** containers with `dns-sync.enable=true` are registered.

### Wildcard Domains

Use `*` as the complete leftmost label to register a wildcard domain:

```yaml
labels:
  dns-sync.enable: "true"
  dns-sync.domains: "*.example.com"
```

`*.example.com` matches any name with one or more labels before
`example.com`, including `api.example.com` and `deep.api.example.com`. It does
not match the base name `example.com`. Partial or non-leading wildcards such as
`api*.example.com` and `api.*.example.com` are not interpreted as wildcards.

ChasquiDNS applies local records in this order:

1. Look for an exact query-name match.
2. Look for wildcard matches from the longest suffix to the shortest suffix.
3. If no local match exists, forward upstream when `forward_unmatched` is
   enabled; otherwise return `NXDOMAIN`.

Once a local domain is selected, its records are used alone. Records from a
broader wildcard are not combined with a more specific match.

Given these records:

| Domain              | Target       |
| ------------------- | ------------ |
| `app.example.com`   | exact        |
| `*.dev.example.com` | dev wildcard |
| `*.example.com`     | broad        |

the matching results are:

| Query                      | Selected domain       | Reason                         |
| -------------------------- | --------------------- | ------------------------------ |
| `app.example.com`          | `app.example.com`     | Exact match wins               |
| `api.dev.example.com`      | `*.dev.example.com`   | Most specific wildcard wins    |
| `deep.api.dev.example.com` | `*.dev.example.com`   | Wildcards match nested names   |
| `www.example.com`          | `*.example.com`       | Broad wildcard fallback        |
| `example.com`              | No local match        | Wildcard does not match apex   |
| `other.net`                | No local match        | No exact or wildcard candidate |

## Configuration

ChasquiDNS uses separate server and sidecar configuration files.

### Server (`config.yml`)

```yaml
mode: server
log_level: debug

listen:
  api_port: 8080
  api_bind: 0.0.0.0
  # Proxies (e.g. a reverse proxy) whose X-Forwarded-For header is trusted when
  # telling a sidecar its host name. Omit when sidecars connect directly.
  trusted_proxies:
    - 10.89.0.0/16

auth:
  api_key: "shared-secret"
  # Keys still accepted while sidecars move to a new api_key (optional).
  previous_api_keys: []
  # Optional: humans signed in through an identity-aware proxy may read
  # the dashboard. Omit to require the API key for every API call.
  browser:
    issuer: https://id.example.com
    allowed_groups:
      - admins

staleness:
  stale_after: 90
  remove_after: 300

plugins:
  dnsserver:
    port: 5053
    upstream_server_ip: 10.0.50.1
    upstream_server_port: 53
    forward_unmatched: true
    upstream_cache_ttl: 30
    rewritten_domains:
      corp.example: lan.example
    flatten_cnames: true
    log_queries: true
  dns_zone_file:
    target_file: /config/zones.txt
    allow_duplicates: true
```

#### API authentication

`POST /api/v1/report` and `GET /api/v1/whoami` require
`Authorization: Bearer <api_key>`. `GET /api/v1/records` and
`GET /api/v1/hosts` accept the same key, or a human vouched for by a trusted
proxy when `auth.browser` is set. Only `GET /api/v1/health` and the dashboard
page itself are public.

For a human, the request's socket peer must be in `listen.trusted_proxies`
and carry exactly one each of `X-Auth-Kind: human`, `X-Auth-Issuer` equal to
`auth.browser.issuer`, nonempty `X-Auth-Subject` and `X-Auth-Session`, and an
`X-Auth-Groups` list containing one of `allowed_groups`. The browser must send
`Sec-Fetch-Site: same-origin`. The proxy has to set these headers itself and
strip any the client sends. A request with an `Authorization` header is judged
on that header alone.

To rotate the key, set the new `api_key`, move the old one to
`previous_api_keys`, roll out the sidecars with the new key, then remove the
old one.

### Sidecar (`config.yml`)

```yaml
mode: sidecar
host_id: auto
host_domain: lan.example

docker:
  socket: unix:///var/run/docker.sock
  label_prefix: "dns-sync."

servers:
  - url: https://dns-server.example.com:8080
    api_key: "shared-secret"

heartbeat_interval: 30
report_ack_timeout: 120

static_records:
  - domain: nas.example.com
    record_type: A
    target: 10.0.50.2
    description: "NAS"
```

`host_id` names the host that CNAME records point at. Set it to the host's
FQDN, or to `auto` to have the servers work it out. With `auto`, the sidecar
calls each server's `GET /api/v1/whoami` in turn at startup. The server
reverse-resolves the IP it sees the sidecar connect from and returns the names
that resolve back to it. The sidecar keeps the names inside `host_domain` and
uses the first one in sorted order. Until a server returns one, it retries
every `heartbeat_interval` without reporting. Every `host_id_check_interval`
seconds (default 300) it checks again, and it exits once its name is no longer
returned, so the restart policy starts it again under the new name.

A server reached through a proxy on the sidecar's own host sees a Docker bridge
address with no name, so list servers on other hosts too.

## Deployment

The examples below run each ChasquiDNS role as a container.

### Docker

```bash
# Server
docker run -d \
  -p 8080:8080 -p 5053:5053/udp \
  -v ./config-server.yml:/app/config.yml \
  chasqui-dns

# Sidecar
docker run -d \
  -v /var/run/docker.sock:/var/run/docker.sock:ro \
  -v ./config-sidecar.yml:/app/config.yml \
  chasqui-dns
```

### Environment Variables

- `CHASQUI_CONFIG` — path to config file (default: `config.yml`)
- `CHASQUI_MODE` — override mode from config (`server` or `sidecar`)

## DNS Server Plugin

The DNS server handles:

- **A records** and **CNAME records** from the record store
- **Wildcard records** with exact-name and longest-suffix precedence
- **Upstream forwarding** for unmatched queries
- **Domain rewriting** (e.g., `corp.example` → `lan.example`)
- **CNAME flattening** — resolves CNAMEs to A records via upstream
- **AAAA queries** → empty NOERROR (no IPv6)
- **HTTPS queries** → empty NOERROR

Answers for registered names use `record_ttl` (seconds) when it is set. Without
it, registered A records get 60 seconds and flattened CNAMEs inherit the TTL of
the target's upstream A record, which can be long (an hour is common) and keeps
clients on a removed host until their caches expire. Forwarded and rewritten
queries for unregistered names always keep the upstream TTL.

## Migration from dns-sync V1

No container label changes required — `dns-sync.*` labels work as-is.

1. Deploy ChasquiDNS servers alongside existing dns-sync
2. Deploy sidecars on all Docker hosts
3. Cut DNS resolution to ChasquiDNS
4. Decommission old dns-sync

## Development

```bash
pip install -e .
chasquidns -c example-config-server.yml
```
