#!/usr/bin/env bash
# Run ChasquiDNS sidecar locally for development.
# Connects to the local server on http://localhost:8080.
#
# Usage: ./run-sidecar.sh

set -euo pipefail

TMPDIR=$(mktemp -d)
SIDECAR_CONFIG="$TMPDIR/sidecar.yml"

API_KEY="${CHASQUI_API_KEY:-local-dev-key}"

cleanup() {
    echo ""
    echo "Shutting down sidecar..."
    rm -rf "$TMPDIR"
    echo "Done."
}
trap cleanup EXIT INT TERM

# --- Generate sidecar config ---
cat > "$SIDECAR_CONFIG" <<EOF
mode: sidecar
log_level: debug

host_id: "localhost"

docker:
  socket: unix:///var/run/docker.sock
  label_prefix: "dns-sync."

servers:
  - url: http://localhost:8053
    api_key: "$API_KEY"

heartbeat_interval: 30

static_records:
  - domain: test.local
    record_type: A
    target: 127.0.0.1
    description: "Local test record"
EOF

echo "==> Starting ChasquiDNS sidecar (connecting to http://localhost:8053)..."
exec python -m chasquidns -c "$SIDECAR_CONFIG"
