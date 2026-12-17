# ChasquiDNS

> DNS record synchronization for Docker infrastructure.
> Named after the Inca relay-runners who carried messages across the empire.

## Quick Start

This runs one server and one sidecar on a single machine with Docker. It needs
Docker with the Compose plugin (v2.23 or later) and `dig` (from `dnsutils` or `bind-utils`).

```bash
git clone https://github.com/carlos-sarmiento/chasqui-dns.git
cd chasqui-dns
docker build -t chasqui-dns .

mkdir -p demo && cd demo
export API_KEY="$(openssl rand -hex 32)"

# The configs are inline so that this also works with a remote Docker
# daemon, where bind-mounted local files would not exist.
cat > compose.yml <<'EOF'
services:
  chasqui-server:
    image: chasqui-dns
    configs:
      - source: server
        target: /app/config.yml
    ports:
      - "127.0.0.1:8080:8080"
      - "127.0.0.1:5053:5053/udp"
  chasqui-sidecar:
    image: chasqui-dns
    depends_on: [chasqui-server]
    restart: unless-stopped
    configs:
      - source: sidecar
        target: /app/config.yml
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock:ro
    networks:
      default:
        aliases: [demo-host.example.test]
  whoami:
    image: nginx:alpine
    labels:
      dns-sync.enable: "true"
      dns-sync.domains: "whoami.example.test"
      dns-sync.description: "Demo container"

configs:
  server:
    content: |
      mode: server
      log_level: info
      listen:
        api_port: 8080
        api_bind: 0.0.0.0
      auth:
        api_key: "${API_KEY}"
      staleness:
        stale_after: 90
        remove_after: 300
      plugins:
        dnsserver:
          port: 5053
          # Docker's embedded resolver: it knows the demo's container
          # names and forwards everything else.
          upstream_server_ip: 127.0.0.11
          upstream_server_port: 53
          forward_unmatched: true
          upstream_cache_ttl: 30
          rewritten_domains: {}
          flatten_cnames: false
          log_queries: true
  sidecar:
    content: |
      mode: sidecar
      log_level: info
      # host_id must be a full DNS name the server can resolve. Here it is
      # the sidecar's network alias above; on a real host, use its own name.
      host_id: demo-host.example.test
      docker:
        socket: unix:///var/run/docker.sock
        label_prefix: "dns-sync."
      servers:
        - url: http://chasqui-server:8080
          api_key: "${API_KEY}"
      heartbeat_interval: 30
      static_records:
        - domain: static.example.test
          record_type: A
          target: 192.0.2.10
          description: "Static record from the sidecar config"
EOF

docker compose up -d
sleep 10
dig @127.0.0.1 -p 5053 +short static.example.test   # 192.0.2.10
dig @127.0.0.1 -p 5053 +short whoami.example.test   # CNAME to demo-host.example.test
curl -s -H "Authorization: Bearer $API_KEY" http://127.0.0.1:8080/api/v1/records
```

Open <http://127.0.0.1:8080/> for the dashboard. The dashboard page loads
without a key, but its record and host lists need either the API key or an
authenticating proxy (see [API authentication](#api-authentication)), so on a
bare install it shows the server health only. `docker compose down` stops the
demo.

A sidecar normally runs on every Docker host and reports to one or more
servers over the network. Set its `servers[].url` to each server's address and
its `host_id` to that host's own DNS name (or `auto`, below). Container records
are `CNAME`s to `host_id`. The server accepts one only when it can resolve the
target, and answers it through `upstream_server_ip`, so that upstream resolver
has to know your hosts' names. Point clients (or your main resolver, for the zones you want) at
the servers' DNS port.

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

Each ChasquiDNS role runs as a container from the same image. The container
reads `/app/config.yml`.

### Docker

```bash
# Server
docker run -d \
  -p 8080:8080 -p 5053:5053/udp \
  -v ./config-server.yml:/app/config.yml:ro \
  chasqui-dns

# Sidecar
docker run -d \
  -v /var/run/docker.sock:/var/run/docker.sock:ro \
  -v ./config-sidecar.yml:/app/config.yml:ro \
  chasqui-dns
```

Build the `chasqui-dns` image with `docker build -t chasqui-dns .` first. No
prebuilt image is published yet.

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
uv sync --all-extras
uv run pytest tests/ -v
./run-server.sh     # local server: API on :8053, DNS on :5053/udp
./run-sidecar.sh    # local sidecar reporting to it
```

`example-config-server.yml` and `example-config-sidecar.yml` show every
option. `HTTP_REPORT_CONTRACT.md` documents the report API for clients other
than the sidecar, and `SPEC.md` holds the original design notes.

`cmd/dnspoll` (Go), `dns_poll.py`, `dns_poll.sh` and `scripts/dns_stress.py`
are load-testing helpers. Build the Go one with `cd cmd/dnspoll && go build`.

## License

MIT. See [LICENSE](LICENSE).