#!/usr/bin/env bash
# Check the loopback web gateway, not the backend alone or a public ingress.
# Override only for hosts whose Nginx listener uses a different port.
set -Eeuo pipefail

gateway_url=${TIMETRACE_GATEWAY_URL:-http://127.0.0.1:19446}
gateway_url=${gateway_url%/}
gateway_host=${TIMETRACE_GATEWAY_HOST:-localhost}

probe() {
  curl --noproxy '*' -sS --max-time 5 -H "Host: ${gateway_host}" "$@"
}

# An unmatched SPA route also returns 200. Check the JSON and the auth gate.
check_status() {
  probe -f "${gateway_url}/$1" | python3 -c '
import json, sys
try:
    response = json.load(sys.stdin)
except ValueError:
    sys.exit(f"expected JSON from /{sys.argv[1]}")
if not isinstance(response, dict) or response.get("status") != sys.argv[2]:
    sys.exit(f"unexpected response from /{sys.argv[1]}")
' "$1" "$2"
}
check_status healthz ok
check_status readyz ready
if [[ $(probe -o /dev/null -w '%{http_code}' "${gateway_url}/metrics") != 401 ]]; then
  echo 'Expected HTTP 401 for unauthenticated /metrics' >&2
  exit 1
fi
probe -f "${gateway_url}/" | grep -F 'id="root"' >/dev/null
