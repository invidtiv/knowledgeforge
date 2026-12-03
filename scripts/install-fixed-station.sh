#!/usr/bin/env bash
set -euo pipefail

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
repo_root=$(cd -- "$script_dir/.." && pwd)
endpoint="${KNOWLEDGEFORGE_MCP_URL:-http://100.115.155.120:8744/mcp}"
issuer="${KNOWLEDGEFORGE_OAUTH_ISSUER:-https://shark.babysharks.fyi}"
app_id=""
machine_id=""
enrollment_token_file=""
write_mcp_config=true

usage() {
    printf '%s\n' \
        'Usage: scripts/install-fixed-station.sh --app-id UUID [options]' \
        '' \
        'Options:' \
        '  --app-id UUID                 OAuth application UUID (required)' \
        '  --machine-id UUID             Stable machine UUID (generated when omitted)' \
        '  --enrollment-token-file PATH  Read the one-use token from a protected file' \
        '  --endpoint URL                Direct Tailscale MCP URL' \
        '  --issuer URL                  OAuth issuer HTTPS URL' \
        '  --skip-mcp-config             Do not update ~/.mcp.json' \
        '  -h, --help                    Show this help' \
        '' \
        'Without --enrollment-token-file, the token is read secretly from the terminal' \
        'or from stdin. Enrollment tokens are never accepted as command arguments.'
}

while (($#)); do
    case "$1" in
        --app-id) app_id=${2:?--app-id requires a UUID}; shift 2 ;;
        --machine-id) machine_id=${2:?--machine-id requires a UUID}; shift 2 ;;
        --enrollment-token-file) enrollment_token_file=${2:?requires a path}; shift 2 ;;
        --endpoint) endpoint=${2:?--endpoint requires a URL}; shift 2 ;;
        --issuer) issuer=${2:?--issuer requires a URL}; shift 2 ;;
        --skip-mcp-config) write_mcp_config=false; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
done

if [[ ! "$endpoint" =~ ^http://100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.[0-9]{1,3}\.[0-9]{1,3}:8744/mcp$ ]]; then
    echo "Endpoint must be the direct Tailscale IPv4 MCP URL: $endpoint" >&2
    exit 1
fi
if [[ ! "$issuer" =~ ^https://[^/?#]+(/[^?#]*)?$ ]]; then
    echo "Issuer must be an HTTPS URL without query or fragment" >&2
    exit 1
fi
if [[ ! "$app_id" =~ ^[0-9a-fA-F-]{36}$ ]]; then
    echo "--app-id is required and must be a UUID" >&2
    exit 1
fi

for required_command in curl install node npx tailscale; do
    command -v "$required_command" >/dev/null 2>&1 || {
        echo "Missing required command: $required_command" >&2
        exit 1
    }
done
tailscale status --json >/dev/null 2>&1 || {
    echo "Tailscale is not connected on this station." >&2
    exit 1
}
station_ip=$(tailscale ip -4 | sed -n '1p')
if [[ ! "$station_ip" =~ ^100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.[0-9]{1,3}\.[0-9]{1,3}$ ]]; then
    echo "Could not determine the station Tailscale IPv4 address." >&2
    exit 1
fi
curl --fail --silent --show-error --max-time 8 "${endpoint%/mcp}/auth/health" >/dev/null

config_dir=${KNOWLEDGEFORGE_REMOTE_CONFIG_DIR:-"${XDG_CONFIG_HOME:-$HOME/.config}/knowledgeforge"}
bin_dir=${KNOWLEDGEFORGE_REMOTE_BIN_DIR:-"$HOME/.local/bin"}
state_file="$config_dir/fixed-station-identity.json"
client_file="$bin_dir/knowledgeforge-station-oauth-client.mjs"
wrapper="$bin_dir/knowledgeforge-mcp-fixed-station"
mcp_config=${KNOWLEDGEFORGE_MCP_CONFIG:-"$HOME/.mcp.json"}
registration_file="$config_dir/fixed-station-registration.json"

install -d -m 700 "$config_dir" "$bin_dir"
install -m 700 "$repo_root/remote/station-oauth-client.mjs" "$client_file"

if [[ -f "$state_file" ]]; then
    existing_registration=$(node "$client_file" registration "$state_file")
    existing_app=$(REGISTRATION="$existing_registration" node -e 'process.stdout.write(JSON.parse(process.env.REGISTRATION).app_id)')
    machine_id=$(REGISTRATION="$existing_registration" node -e 'process.stdout.write(JSON.parse(process.env.REGISTRATION).machine_id)')
    normalized_app_id=$(APP_ID="$app_id" node -e 'process.stdout.write(process.env.APP_ID.toLowerCase())')
    if [[ "$existing_app" != "$normalized_app_id" ]]; then
        echo "Existing station identity belongs to a different OAuth app: $state_file" >&2
        exit 1
    fi
    echo "Reusing existing fixed-station identity $machine_id"
else
    if [[ -z "$machine_id" ]]; then
        machine_id=$(node -e 'process.stdout.write(crypto.randomUUID())')
    fi
    node "$client_file" init "$issuer" "$app_id" "$machine_id" "$state_file"
fi

if node "$client_file" token "$state_file" >/dev/null 2>&1; then
    echo "Fixed-station identity is already enrolled."
elif [[ -n "$enrollment_token_file" ]]; then
    if [[ ! -f "$enrollment_token_file" ]]; then
        echo "Enrollment token file not found: $enrollment_token_file" >&2
        exit 1
    fi
    node "$client_file" enroll "$state_file" <"$enrollment_token_file"
elif [[ -t 0 ]]; then
    read -r -s -p "One-use OAuth enrollment token: " enrollment_token
    echo
    printf '%s\n' "$enrollment_token" | node "$client_file" enroll "$state_file"
    unset enrollment_token
else
    node "$client_file" enroll "$state_file"
fi

registration_tmp=$(mktemp "$config_dir/fixed-station-registration.XXXXXX")
trap 'rm -f -- "$registration_tmp"' EXIT
REGISTRATION_STATE="$state_file" REGISTRATION_IP="$station_ip" REGISTRATION_CLIENT="$client_file" \
    node -e '
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const identity = JSON.parse(execFileSync(process.env.REGISTRATION_CLIENT, ["registration", process.env.REGISTRATION_STATE], {encoding:"utf8"}));
fs.writeFileSync(process.argv[1], JSON.stringify({...identity, tailscale_ip: process.env.REGISTRATION_IP}, null, 2) + "\n", {mode:0o600});
' "$registration_tmp"
chmod 600 "$registration_tmp"
mv -f -- "$registration_tmp" "$registration_file"
trap - EXIT

wrapper_tmp=$(mktemp "$bin_dir/knowledgeforge-mcp-fixed-station.XXXXXX")
trap 'rm -f -- "$wrapper_tmp"' EXIT
sed -e "s|@CLIENT@|$client_file|g" -e "s|@STATE@|$state_file|g" -e "s|@ENDPOINT@|$endpoint|g" \
    "$repo_root/remote/knowledgeforge-mcp-fixed-station.in" >"$wrapper_tmp"
chmod 700 "$wrapper_tmp"
mv -f -- "$wrapper_tmp" "$wrapper"
trap - EXIT

if $write_mcp_config; then
    install -d -m 700 "$(dirname -- "$mcp_config")"
    [[ ! -f "$mcp_config" ]] || cp -p -- "$mcp_config" "$mcp_config.bak"
    MCP_CONFIG_PATH="$mcp_config" KF_WRAPPER_PATH="$wrapper" node <<'NODE'
const fs = require('node:fs');
const path = process.env.MCP_CONFIG_PATH;
const config = fs.existsSync(path) ? JSON.parse(fs.readFileSync(path, 'utf8')) : {};
config.mcpServers ??= {};
config.mcpServers.knowledgeforge = {
  command: process.env.KF_WRAPPER_PATH,
  args: [],
  description: 'KnowledgeForge fixed station over private Tailscale MCP',
};
const temporary = `${path}.tmp-${process.pid}`;
fs.writeFileSync(temporary, `${JSON.stringify(config, null, 2)}\n`, {mode:0o600});
fs.renameSync(temporary, path);
fs.chmodSync(path, 0o600);
NODE
fi

echo "Fixed-station identity enrolled."
echo "Registration record (not secret): $registration_file"
echo "An operator must add that record to the KnowledgeForge server allowlist before MCP access succeeds."
echo "Installed MCP wrapper: $wrapper"
