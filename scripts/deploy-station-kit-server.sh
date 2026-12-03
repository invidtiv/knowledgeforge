#!/usr/bin/env bash
set -euo pipefail

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
repo_root=$(cd -- "$script_dir/.." && pwd)
user_unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
unit_template="$repo_root/deploy/systemd/user/knowledgeforge-station-kit.service.in"
unit_path="$user_unit_dir/knowledgeforge-station-kit.service"
port=8750

for required_command in tailscale systemctl curl install sed ss shred; do
    command -v "$required_command" >/dev/null 2>&1 || {
        echo "Missing required command: $required_command" >&2
        exit 1
    }
done

tailscale_ip=$(tailscale ip -4 | sed -n '1p')
if [[ ! "$tailscale_ip" =~ ^100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.[0-9]{1,3}\.[0-9]{1,3}$ ]]; then
    echo "Expected a Tailscale CGNAT IPv4 address, got: ${tailscale_ip:-<none>}" >&2
    exit 1
fi
if [[ ! -x "$repo_root/.venv/bin/python" ]]; then
    echo "Missing project Python environment: $repo_root/.venv/bin/python" >&2
    exit 1
fi

existing_listener=$(ss -ltnH "sport = :$port" | awk '{print $4}' || true)
if [[ -n "$existing_listener" && "$existing_listener" != "$tailscale_ip:$port" ]]; then
    echo "Port $port is already used outside the intended Tailscale address:" >&2
    printf '%s\n' "$existing_listener" >&2
    exit 1
fi

install -d -m 700 "$user_unit_dir"
unit_tmp=$(mktemp "$user_unit_dir/knowledgeforge-station-kit.service.XXXXXX")
trap 'shred --remove "$unit_tmp" 2>/dev/null || true' EXIT
sed -e "s|@REPO_ROOT@|$repo_root|g" -e "s|@TAILSCALE_IP@|$tailscale_ip|g" \
    "$unit_template" >"$unit_tmp"
chmod 600 "$unit_tmp"
mv -f -- "$unit_tmp" "$unit_path"
trap - EXIT

systemctl --user daemon-reload
systemctl --user enable knowledgeforge-station-kit.service >/dev/null
systemctl --user restart knowledgeforge-station-kit.service

for attempt in 1 2 3 4 5; do
    if curl --fail --silent --max-time 3 \
        "http://$tailscale_ip:$port/healthz" >/dev/null; then
        break
    fi
    if [[ "$attempt" == 5 ]]; then
        systemctl --user --no-pager --full status knowledgeforge-station-kit.service >&2 || true
        exit 1
    fi
    sleep 1
done

listeners=$(ss -ltnH "sport = :$port" | awk '{print $4}')
if [[ "$listeners" != "$tailscale_ip:$port" ]]; then
    echo "Station-kit listener is not restricted to $tailscale_ip:$port:" >&2
    printf '%s\n' "$listeners" >&2
    exit 1
fi

curl --fail --silent --show-error --max-time 5 \
    "http://$tailscale_ip:$port/manifest.json" \
    | "$repo_root/.venv/bin/python" -c '
import json, sys
manifest = json.load(sys.stdin)
assert manifest["kit"] == "knowledgeforge-station-kit"
assert set(manifest["artifacts"]) == {
    "knowledgeforge-station-kit.tar.gz",
    "knowledgeforge-station-kit.zip",
}
assert "private key" in manifest["security"]
'

echo "Station kit is available only on http://$tailscale_ip:$port/"
