# ChasquiDNS — Specification

> DNS record synchronization for Docker infrastructure. Named after the Inca
> relay-runners who carried messages across the empire.

## Overview

ChasquiDNS is a single Docker image that operates in one of two modes:

- **Sidecar** — runs on every Docker host, watches for containers and reports
  DNS records to one or more ChasquiDNS servers
- **Server** — receives records from sidecars, runs a DNS server, and serves a
  web UI showing all registered records

## Architecture

```text
┌──────────────┐  ┌──────────────┐  ┌──────────────┐
│  Host A      │  │  Host B      │  │  Host C      │
│  (sidecar)   │  │  (sidecar)   │  │  (sidecar)   │
│              │  │              │  │              │
│ Docker sock  │  │ Docker sock  │  │ Docker sock  │
│ + config     │  │ + config     │  │ + config     │
└──────┬───────┘  └──────┬───────┘  └──────┬───────┘
       │                 │                 │
       │.     gRPC / WebSocket / HTTP      │
       └─────────────────┬─────────────────┘
                         │
             ┌───────────▼─────────┐
             │  ChasquiDNS Server  │
             │                     │
             │  ┌────────────────┐ │
             │  │  Record Store  │ │
             │  └────────┬───────┘ │
             │           │         │
             │  ┌────────▼───────┐ │
             │  │ Plugin System  │ │
             │  │ - DNS Server   │ │
             │  │ - Zone File    │ │
             │  │ - Print Labels │ │
             │  └────────────────┘ │
             │                     │
             │  ┌────────────────┐ │
             │  │ Web UI         │ │
             │  └────────────────┘ │
             └─────────────────────┘
```

Multiple servers are supported — sidecars can report to N servers
simultaneously.

## Modes

### Sidecar Mode

**Purpose:** Discover DNS records and report them to servers.

**Record Sources:**

1. **Docker socket** — watches container events in real-time (start/stop/die),
   no polling. On startup, does a full container list to seed initial state.
2. **Config file** — static/additional DNS records defined in YAML config.
   Hot-reloaded on file change (via inotify/watchdog).

**Reporting:**

- Pushes full record set to all configured servers on every change
- Periodic full sync as a heartbeat (configurable interval, default 30s)
- Includes host identity metadata (hostname, IP) with each report
- With `host_id: auto`, asks the servers for its host name before the first
  report (see `GET /api/v1/whoami`) and exits with status 1 once that name no
  longer resolves to the host, so the restart policy picks up a rename
- Exits with status 1 when no server has acknowledged a report for
  `report_ack_timeout` seconds (default 120s, below the server's
  `remove_after`), so the container restart policy restarts it. A restart
  rebuilds the container's networking, which recovers a sidecar that started
  before the host resolver was configured and fell back to public DNS

**Docker Label Convention (unchanged from V1):**

- `dns-sync.enable=true` — opt-in for DNS registration
- `dns-sync.domains=foo.example.com,bar.example.com` — comma-separated domain
  list
- `dns-sync.service_name=myservice` — optional service name override
- `dns-sync.description=My Service` — optional description
- `dns-sync.dns.register=true/false` — plugin-specific registration toggle
- `dns-sync.dns.domains=...` — plugin-specific domain override
- `dns-sync.dnsserver.register=true/false` — DNS server plugin toggle
- `dns-sync.dnsserver.domains=...` — DNS server plugin domain override
- `dns-sync.show_in_dashboard=false` — (legacy, ignored)
- `dns-sync.category=...` — (legacy, ignored)

Label prefix: `dns-sync.` (matches V1 exactly).

**Only running containers** with `dns-sync.enable=true` are reported.

### Server Mode

**Purpose:** Aggregate records from sidecars, serve DNS, run plugins.

**Components:**

1. **Sidecar Listener** — accepts connections from sidecars, maintains per-host
   record sets
2. **Record Store** — in-memory aggregation of all records across all sidecars,
   with host-level staleness detection
3. **Plugin System** — processes the aggregated record set
4. **Web UI** — displays all registered records with their source host

**Staleness:**

- If a sidecar hasn't reported in `stale_after` seconds (default: 90s, 3×
  heartbeat), its records are marked stale but kept
- If a sidecar hasn't reported in `remove_after` seconds (default: 300s), its
  records are removed
- Web UI shows stale/healthy status per sidecar

## Sidecar ↔ Server Protocol

### Transport

HTTP/REST with JSON payloads. Simple, debuggable, no exotic dependencies.

### Endpoints (Server)

**`POST /api/v1/report`** — Sidecar pushes its full record set

```json
{
  "host_id": "docker1.hosts.lan.example",
  "host_ip": "10.0.50.5",
  "timestamp": "2026-03-17T04:30:00Z",
  "records": [
    {
      "domain": "grafana.corp.example",
      "record_type": "CNAME",
      "target": "docker1.hosts.lan.example",
      "source": "docker",
      "container_name": "grafana",
      "service_name": "grafana",
      "description": "Monitoring Dashboard",
      "labels": {
        "enable": "true",
        "domains": "grafana.corp.example",
        "description": "Monitoring Dashboard"
      }
    }
  ]
}
```

**`GET /api/v1/records`** — Returns all aggregated records (used by Web UI and
cross-server queries)

**`GET /api/v1/hosts`** — Returns registered sidecar hosts with status

**`GET /api/v1/health`** — Server health check

**`GET /api/v1/whoami`** — Returns the caller's IP and the host names that
resolve to it. The server reverse-resolves the IP, keeps the PTR names whose
forward lookup returns that IP, and sorts them. It uses `X-Forwarded-For` only
when the connection comes from a `listen.trusted_proxies` network. Requires
the API key.

```json
{
  "status": "ok",
  "ip": "10.0.50.3",
  "names": ["devhost.hosts.lan.example", "devmachine.hosts.lan.example"]
}
```

### Authentication

Shared secret (API key) passed as `Authorization: Bearer <token>` header.
Configured in both sidecar and server config.

## Plugin System

Plugins receive the full aggregated record set on every change. Same concept as
V1 but cleaner.

### Plugin Interface

```python
class ChasquiPlugin(ABC):
    """Base class for all ChasquiDNS plugins."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Plugin name used in config."""
        ...

    @abstractmethod
    async def configure(self, config: dict) -> None:
        """Called once with plugin-specific config."""
        ...

    @abstractmethod
    async def process_records(self, records: list[DnsRecord]) -> None:
        """Called whenever the record set changes."""
        ...

    async def shutdown(self) -> None:
        """Called on graceful shutdown."""
        ...
```

### Included Plugins

#### `dnsserver`

Full-featured DNS server. Carries forward from V1:

- Configurable listen port
- Upstream DNS forwarding (IP + port)
- Forward unmatched queries
- Domain rewriting rules (`corp.example` → `lan.example`)
- CNAME flattening
- Query logging (structured, to OpenObserve)
- AAAA → empty response (no IPv6)
- HTTPS record → empty response

#### `dns_zone_file`

Writes a formatted zone file on record changes. Change detection before writes.

#### `print_all_labels`

Debug plugin — dumps all labels to file or stdout. Optional run-once mode.

## Web UI

Lightweight web UI served by the server process (same port or separate config).

**Features:**

- List all DNS records across all sidecars
- Group by host, sort by domain
- Show record type (A/CNAME), target, source (docker/config), container name
- Show sidecar health: last seen, record count, stale/healthy
- Auto-refresh (WebSocket or polling)
- Search/filter by domain name

**Tech:** Simple HTML + vanilla JS, served by the same async web framework
(aiohttp/FastAPI). No build step, no npm.

## Configuration

### Server Config (`config.yml`)

```yaml
mode: server

log_level: debug

listen:
  api_port: 8080        # HTTP API + Web UI
  api_bind: 0.0.0.0
  trusted_proxies:      # optional; proxies whose X-Forwarded-For is trusted
    - 10.89.0.0/16

auth:
  api_key: "shared-secret-here"

staleness:
  stale_after: 90       # seconds before marking sidecar stale
  remove_after: 300     # seconds before removing stale sidecar records

plugins:
  dnsserver:
    port: 5053
    upstream_server_ip: 10.0.50.1
    upstream_server_port: 53
    forward_unmatched: true
    rewritten_domains:
      corp.example: lan.example
    flatten_cnames: true
    log_queries: true
  dns_zone_file:
    target_file: /config/zones.txt
    allow_duplicates: true
  # print_all_labels:
  #   target_file: /config/labels.txt
  #   run_once: true

open_observe:
  instance_host: "dns-server-1"
  url: "https://central-logs.corp.example/"
  stream: "chasqui_dns"
  username: "chasqui@corp.example"
  password: "secret"
```

### Sidecar Config (`config.yml`)

```yaml
mode: sidecar

log_level: debug

host_id: auto                    # or an FQDN, e.g. "docker1.hosts.lan.example"
host_domain: lan.example      # required with auto; detected name must be in it
host_id_check_interval: 300      # seconds between rechecks of a detected name

docker:
  socket: unix:///var/run/docker.sock
  label_prefix: "dns-sync."        # default, matches V1

servers:
  - url: https://dns-server-1.hosts.lan.example:8080
    api_key: "shared-secret-here"
  - url: https://dns-server-2.hosts.lan.example:8080
    api_key: "shared-secret-here"

heartbeat_interval: 30  # seconds between full syncs
report_ack_timeout: 120  # seconds without an acknowledged report before exiting

# Additional static records (not from Docker)
static_records:
  - domain: nas.corp.example
    record_type: A
    target: 10.0.50.2
    description: "NAS static record"
  - domain: printer.corp.example
    record_type: A
    target: 10.0.50.50
    description: "Network printer"

open_observe:
  instance_host: "sidecar-1"
  url: "https://central-logs.corp.example/"
  stream: "chasqui_dns"
  username: "chasqui@corp.example"
  password: "secret"
```

## Config Validation

Both modes validate config on startup and fail fast with clear error messages.
Same philosophy as V1's `ThrowIfConfigIsInvalid`.

## Docker Image

Single `Dockerfile`, multi-arch (amd64 + arm64). Python 3.12+ base.

```dockerfile
FROM python:3.12-slim
# ...
ENTRYPOINT ["python", "-m", "chasquidns"]
```

Mode is determined by `config.yml` (or `CHASQUI_MODE=server|sidecar` env var).

## Project Structure

```text
chasquidns/
├── pyproject.toml
├── Dockerfile
├── README.md
├── example-config-server.yml
├── example-config-sidecar.yml
├── src/
│   └── chasquidns/
│       ├── __main__.py          # entrypoint
│       ├── config.py            # config loading + validation
│       ├── models.py            # DnsRecord, HostReport, etc.
│       ├── logging.py           # structured logging + OpenObserve
│       ├── server/
│       │   ├── __init__.py
│       │   ├── app.py           # HTTP API + Web UI server
│       │   ├── record_store.py  # in-memory record aggregation
│       │   └── ui/              # static HTML/JS/CSS
│       │       └── index.html
│       ├── sidecar/
│       │   ├── __init__.py
│       │   ├── runner.py        # main sidecar loop
│       │   ├── docker_watcher.py # Docker socket event watcher
│       │   ├── config_watcher.py # file change watcher
│       │   └── reporter.py      # HTTP client to servers
│       └── plugins/
│           ├── __init__.py
│           ├── base.py          # ChasquiPlugin ABC
│           ├── registry.py      # plugin discovery
│           ├── dnsserver.py     # DNS server plugin
│           ├── zone_file.py     # zone file writer
│           └── print_labels.py  # label dumper
├── tests/
│   ├── test_config.py
│   ├── test_record_store.py
│   ├── test_docker_watcher.py
│   ├── test_plugins/
│   │   ├── test_dnsserver.py
│   │   └── test_zone_file.py
│   └── conftest.py
└── .github/
    └── workflows/
        └── build.yml
```

## Key Python Dependencies

- **`docker`** — Docker Engine SDK for Python (socket watching)
- **`dnslib`** — lightweight DNS server/client (replaces ARSoft.Tools.Net)
- **`fastapi` + `uvicorn`** — HTTP API + WebSocket + static file serving
- **`pydantic`** — config validation + data models
- **`watchdog`** — file system change monitoring
- **`httpx`** — async HTTP client (sidecar → server reporting)
- **`structlog`** — structured logging
- **`pyyaml`** — config parsing

## Migration Path

1. Deploy ChasquiDNS servers alongside existing dns-sync
2. Deploy sidecars on all hosts — they'll report to the new servers
3. Cut DNS resolution over to ChasquiDNS servers (update upstream pointer /
   firewall rules)
4. Decommission old dns-sync containers
5. No container label changes required — `dns-sync.*` labels work as-is
