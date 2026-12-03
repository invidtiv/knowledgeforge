#!/usr/bin/env bash
set -euo pipefail

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
repo_root=$(cd -- "$script_dir/.." && pwd)
config_dir="${XDG_CONFIG_HOME:-$HOME/.config}/knowledgeforge"
user_unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
unit_template="$repo_root/deploy/systemd/user/knowledgeforge-auth-gateway.service.in"
unit_path="$user_unit_dir/knowledgeforge-auth-gateway.service"
tailscale_env="$config_dir/tailscale.env"
station_allowlist="$config_dir/fixed-stations.json"

for required_command in tailscale systemctl curl install sed ss stat; do
    if ! command -v "$required_command" >/dev/null 2>&1; then
        echo "Missing required command: $required_command" >&2
        exit 1
    fi
done

tailscale_ip=$(tailscale ip -4 | sed -n '1p')
if [[ ! "$tailscale_ip" =~ ^100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.[0-9]{1,3}\.[0-9]{1,3}$ ]]; then
    echo "Expected a Tailscale CGNAT IPv4 address, got: ${tailscale_ip:-<none>}" >&2
    exit 1
fi

if [[ ! -x "$repo_root/.venv/bin/python" ]]; then
    echo "Missing project virtual environment: $repo_root/.venv/bin/python" >&2
    echo "Create the venv inside this project; never recreate the shared ~/.venv." >&2
    exit 1
fi

if [[ ! -f "$config_dir/secrets.env" ]]; then
    echo "Missing $config_dir/secrets.env" >&2
    echo "Provision KNOWLEDGEFORGE_AUTH_X_AUTH_SECRET before deployment." >&2
    exit 1
fi

install -d -m 700 "$config_dir"
if [[ ! -e "$station_allowlist" ]]; then
    station_allowlist_tmp=$(mktemp "$config_dir/fixed-stations.XXXXXX")
    trap 'rm -f -- "$station_allowlist_tmp"' EXIT
    printf '{\n  "stations": []\n}\n' >"$station_allowlist_tmp"
    chmod 600 "$station_allowlist_tmp"
    mv -- "$station_allowlist_tmp" "$station_allowlist"
    trap - EXIT
elif [[ ! -f "$station_allowlist" ]]; then
    echo "Fixed-station allowlist is not a regular file: $station_allowlist" >&2
    exit 1
elif [[ $(stat -c '%a' "$station_allowlist") != "600" ]]; then
    echo "Fixed-station allowlist must have mode 600: $station_allowlist" >&2
    exit 1
fi
tailscale_env_tmp=$(mktemp "$config_dir/tailscale.env.XXXXXX")
trap 'rm -f -- "$tailscale_env_tmp"' EXIT
{
    printf 'KNOWLEDGEFORGE_AUTH_GATEWAY_HOST=%s\n' "$tailscale_ip"
    printf 'KNOWLEDGEFORGE_AUTH_PUBLIC_BASE_URL=http://%s:8744\n' "$tailscale_ip"
} >"$tailscale_env_tmp"
chmod 600 "$tailscale_env_tmp"
mv -f -- "$tailscale_env_tmp" "$tailscale_env"
trap - EXIT

install -d -m 700 "$user_unit_dir"
unit_tmp=$(mktemp "$user_unit_dir/knowledgeforge-auth-gateway.service.XXXXXX")
trap 'rm -f -- "$unit_tmp"' EXIT
sed "s|@REPO_ROOT@|$repo_root|g" "$unit_template" >"$unit_tmp"
chmod 644 "$unit_tmp"
mv -f -- "$unit_tmp" "$unit_path"
trap - EXIT

# The old socket bridge was solely for the public Nginx Proxy Manager route.
systemctl --user disable --now knowledgeforge-auth-gateway-npm-bridge.service >/dev/null 2>&1 || true
# This superseded unit exposed the raw MCP server on the gateway port.
systemctl --user disable --now knowledgeforge-mcp-tailscale.service >/dev/null 2>&1 || true

systemctl --user daemon-reload
systemctl --user enable knowledgeforge-auth-gateway.service >/dev/null
systemctl --user restart knowledgeforge-auth-gateway.service

sleep 1
curl --fail --silent --show-error --max-time 5 \
    "http://$tailscale_ip:8744/auth/health" \
    | "$repo_root/.venv/bin/python" -c '
import json, sys
health = json.load(sys.stdin)
assert health["station_oauth_enabled"] is True
assert health["station_oauth_allowlist_ready"] is True
'

if ss -ltnH "sport = :8744" | awk '{print $4}' | grep -Evq "^${tailscale_ip}:8744$"; then
    echo "Port 8744 has a listener outside the Tailscale IPv4 address:" >&2
    ss -ltnp "sport = :8744" >&2
    exit 1
fi

echo "KnowledgeForge is listening only on http://$tailscale_ip:8744"
