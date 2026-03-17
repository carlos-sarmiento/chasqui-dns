#!/usr/bin/env bash
# Run ChasquiDNS server locally for development.
#
# Usage: ./run-server.sh

set -euo pipefail

TMPDIR=$(mktemp -d)
SERVER_CONFIG="$TMPDIR/server.yml"

API_KEY="${CHASQUI_API_KEY:-local-dev-key}"

cleanup() {
    echo ""
    echo "Shutting down server..."
    rm -rf "$TMPDIR"
    echo "Done."
}
trap cleanup EXIT INT TERM

# --- Generate server config ---
cat > "$SERVER_CONFIG" <<EOF
mode: server
log_level: debug

listen:
  api_port: 8053
  api_bind: 127.0.0.1

auth:
  api_key: "$API_KEY"

staleness:
  stale_after: 90
  remove_after: 300

plugins:
  dnsserver:
    port: 5053
    upstream_server_ip: 127.0.0.53
    upstream_server_port: 53
    forward_unmatched: true
    log_queries: true
    rewritten_domains: {}
    flatten_cnames: true
EOF

echo "==> Starting ChasquiDNS server (API :8053, DNS :5053/udp)..."
echo ""
echo "    Test DNS:  dig @127.0.0.1 -p 5053 test.local"
echo "    Test API:  curl -H 'Authorization: Bearer $API_KEY' http://localhost:8053/api/v1/records"
echo ""

exec python -m chasquidns -c "$SERVER_CONFIG"
