#!/usr/bin/env bash
set -euo pipefail

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
repo_root=$(cd -- "$script_dir/.." && pwd)
skills_source="$repo_root/remote/skills"
endpoint="${KNOWLEDGEFORGE_MCP_URL:-http://100.115.155.120:8744/mcp}"
secret_file=""
prompt_for_secret=true
check_tailscale=true
check_health=true
write_mcp_config=true

usage() {
    cat <<'EOF'
Usage: scripts/install-remote-client.sh [options]

Installs the private KnowledgeForge MCP wrapper and remote-agent skills.

Options:
  --endpoint URL       Tailscale MCP URL (default: http://100.115.155.120:8744/mcp)
  --secret-file PATH   Read X-Auth from a local file without exposing it in argv
  --no-prompt          Require the secret through env or --secret-file
  --skip-tailscale     Skip the local Tailscale connectivity precheck
  --skip-health        Skip the server health request
  --skip-mcp-config    Do not add the wrapper to ~/.mcp.json
  -h, --help           Show this help

Environment:
  KNOWLEDGEFORGE_X_AUTH_SECRET  Non-interactive secret input
  KNOWLEDGEFORGE_MCP_URL        Endpoint override
EOF
}

while (($#)); do
    case "$1" in
        --endpoint)
            endpoint=${2:?--endpoint requires a URL}
            shift 2
            ;;
        --secret-file)
            secret_file=${2:?--secret-file requires a path}
            shift 2
            ;;
        --no-prompt)
            prompt_for_secret=false
            shift
            ;;
        --skip-tailscale)
            check_tailscale=false
            shift
            ;;
        --skip-health)
            check_health=false
            shift
            ;;
        --skip-mcp-config)
            write_mcp_config=false
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

if [[ ! "$endpoint" =~ ^http://100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.[0-9]{1,3}\.[0-9]{1,3}:8744/mcp$ ]]; then
    echo "Endpoint must be a direct Tailscale IPv4 MCP URL, not a public hostname: $endpoint" >&2
    exit 1
fi

for required_command in curl install node npx; do
    if ! command -v "$required_command" >/dev/null 2>&1; then
        echo "Missing required command: $required_command" >&2
        exit 1
    fi
done

if $check_tailscale; then
    if ! command -v tailscale >/dev/null 2>&1 || ! tailscale status --json >/dev/null 2>&1; then
        echo "Tailscale is not installed, connected, or authorized on this PC." >&2
        exit 1
    fi
fi

health_url=${endpoint%/mcp}/auth/health
if $check_health; then
    curl --fail --silent --show-error --max-time 8 "$health_url" >/dev/null
fi

x_auth_secret=${KNOWLEDGEFORGE_X_AUTH_SECRET:-}
if [[ -n "$secret_file" ]]; then
    if [[ ! -f "$secret_file" ]]; then
        echo "Secret file not found: $secret_file" >&2
        exit 1
    fi
    IFS= read -r x_auth_secret <"$secret_file" || true
elif [[ -z "$x_auth_secret" ]] && $prompt_for_secret && [[ -t 0 ]]; then
    read -r -s -p "KnowledgeForge X-Auth secret: " x_auth_secret
    echo
fi

if [[ -z "$x_auth_secret" ]]; then
    echo "No X-Auth secret supplied. Use an interactive prompt, --secret-file, or KNOWLEDGEFORGE_X_AUTH_SECRET." >&2
    exit 1
fi

config_dir=${KNOWLEDGEFORGE_REMOTE_CONFIG_DIR:-"${XDG_CONFIG_HOME:-$HOME/.config}/knowledgeforge"}
bin_dir=${KNOWLEDGEFORGE_REMOTE_BIN_DIR:-"$HOME/.local/bin"}
codex_skills_dir=${KNOWLEDGEFORGE_CODEX_SKILLS_DIR:-"$HOME/.codex/skills"}
agent_skills_dir=${KNOWLEDGEFORGE_AGENT_SKILLS_DIR:-"$HOME/.agents/skills"}
mcp_config=${KNOWLEDGEFORGE_MCP_CONFIG:-"$HOME/.mcp.json"}
remote_env="$config_dir/remote.env"
wrapper="$bin_dir/knowledgeforge-mcp-remote"

install -d -m 700 "$config_dir" "$bin_dir" "$codex_skills_dir" "$agent_skills_dir"

remote_env_tmp=$(mktemp "$config_dir/remote.env.XXXXXX")
trap 'rm -f -- "$remote_env_tmp"' EXIT
{
    printf 'KNOWLEDGEFORGE_MCP_URL=%q\n' "$endpoint"
    printf 'KNOWLEDGEFORGE_X_AUTH_SECRET=%q\n' "$x_auth_secret"
} >"$remote_env_tmp"
chmod 600 "$remote_env_tmp"
mv -f -- "$remote_env_tmp" "$remote_env"
trap - EXIT

wrapper_tmp=$(mktemp "$bin_dir/knowledgeforge-mcp-remote.XXXXXX")
trap 'rm -f -- "$wrapper_tmp"' EXIT
cat >"$wrapper_tmp" <<'WRAPPER'
#!/usr/bin/env bash
set -euo pipefail

remote_env=${KNOWLEDGEFORGE_REMOTE_ENV:-"${XDG_CONFIG_HOME:-$HOME/.config}/knowledgeforge/remote.env"}
if [[ ! -r "$remote_env" ]]; then
    echo "KnowledgeForge remote environment is missing: $remote_env" >&2
    exit 1
fi

set -a
# shellcheck disable=SC1090
source "$remote_env"
set +a

: "${KNOWLEDGEFORGE_MCP_URL:?Missing KNOWLEDGEFORGE_MCP_URL}"
: "${KNOWLEDGEFORGE_X_AUTH_SECRET:?Missing KNOWLEDGEFORGE_X_AUTH_SECRET}"

exec npx -y mcp-remote \
    "$KNOWLEDGEFORGE_MCP_URL" \
    --transport http-only \
    --header "X-Auth: $KNOWLEDGEFORGE_X_AUTH_SECRET"
WRAPPER
chmod 700 "$wrapper_tmp"
mv -f -- "$wrapper_tmp" "$wrapper"
trap - EXIT

for skill_name in knowledgeforge-remote kfreport-mcp; do
    for skill_root in "$codex_skills_dir" "$agent_skills_dir"; do
        install -d -m 700 "$skill_root/$skill_name"
        cp -a "$skills_source/$skill_name/." "$skill_root/$skill_name/"
    done
done

if $write_mcp_config; then
    install -d -m 700 "$(dirname -- "$mcp_config")"
    if [[ -f "$mcp_config" ]]; then
        cp -p -- "$mcp_config" "$mcp_config.bak"
    fi
    MCP_CONFIG_PATH="$mcp_config" KF_WRAPPER_PATH="$wrapper" node <<'NODE'
const fs = require("fs");
const path = process.env.MCP_CONFIG_PATH;
let config = {};
if (fs.existsSync(path)) {
  config = JSON.parse(fs.readFileSync(path, "utf8"));
}
if (!config.mcpServers || typeof config.mcpServers !== "object") {
  config.mcpServers = {};
}
config.mcpServers.knowledgeforge = {
  command: process.env.KF_WRAPPER_PATH,
  args: [],
  description: "KnowledgeForge over private Tailscale MCP"
};
const temporary = `${path}.tmp-${process.pid}`;
fs.writeFileSync(temporary, `${JSON.stringify(config, null, 2)}\n`, { mode: 0o600 });
fs.renameSync(temporary, path);
fs.chmodSync(path, 0o600);
NODE
fi

unset x_auth_secret
echo "Installed private KnowledgeForge MCP wrapper: $wrapper"
echo "Installed knowledgeforge-remote and kfreport-mcp skills for Codex and agent clients."
if $write_mcp_config; then
    echo "Updated MCP config (backup: $mcp_config.bak when a prior file existed): $mcp_config"
fi
echo "Verified tailnet health: $health_url"
