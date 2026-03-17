#!/usr/bin/env bash
# Dump all DNS records from a running ChasquiDNS server.
#
# Usage: ./dump-records.sh [-s URL] [-k API_KEY]
#   -s URL       Server URL (default: $CHASQUI_SERVER_URL or http://localhost:8053)
#   -k API_KEY   API key    (default: $CHASQUI_API_KEY or local-dev-key)

set -euo pipefail

while getopts "s:k:" opt; do
  case $opt in
    s) SERVER_URL="$OPTARG" ;;
    k) API_KEY="$OPTARG" ;;
    *) echo "Usage: $0 [-s URL] [-k API_KEY]" >&2; exit 1 ;;
  esac
done

SERVER_URL="${SERVER_URL:-${CHASQUI_SERVER_URL:-http://localhost:8053}}"
API_KEY="${API_KEY:-${CHASQUI_API_KEY:-local-dev-key}}"

curl -sf -H "Authorization: Bearer $API_KEY" "$SERVER_URL/api/v1/records" | python -m json.tool
