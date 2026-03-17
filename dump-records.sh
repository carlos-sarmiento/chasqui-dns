#!/usr/bin/env bash
# Dump all DNS records from a running ChasquiDNS server.
#
# Usage: ./dump-records.sh [URL]
#   URL defaults to http://localhost:8053

set -euo pipefail

SERVER_URL="${1:-http://localhost:8053}"
API_KEY="${CHASQUI_API_KEY:-local-dev-key}"

curl -sf -H "Authorization: Bearer $API_KEY" "$SERVER_URL/api/v1/records" | python -m json.tool
