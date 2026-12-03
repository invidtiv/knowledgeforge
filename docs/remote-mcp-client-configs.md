# Remote MCP Client Configuration

KnowledgeForge is available to remote PCs only through the Tailscale interface.

Last verified: 2026-07-30.

## Network contract

```text
Remote tailnet PC
    |
    | Tailscale WireGuard tunnel
    v
http://100.115.155.120:8744/mcp
    |
    | X-Auth or fixed-station OAuth gateway
    v
http://127.0.0.1:8743/mcp
```

| Endpoint | Audience | Authentication |
|---|---|---|
| `http://127.0.0.1:8743/mcp` | Processes on the server | Local-only |
| `http://100.115.155.120:8744/mcp` | Authorized tailnet PCs | `X-Auth` or fixed-station OAuth |
| `http://100.115.155.120:8744/auth/health` | Tailnet health probes | None |

There is no supported public hostname, public IP, Funnel, or Internet fallback.
The direct HTTP connection is carried inside Tailscale's encrypted tunnel.

For fixed unattended PCs, use `install-fixed-station.sh` or
`install-fixed-station.ps1` and follow
[fixed-station OAuth](fixed-station-oauth.md). The original installer remains
available for the existing authentication path.

## Recommended installer

From a KnowledgeForge checkout on Linux/macOS:

```bash
scripts/install-remote-client.sh
```

On Windows PowerShell:

```powershell
.\scripts\install-remote-client.ps1
```

The installer:

- verifies that the local PC is connected to Tailscale;
- verifies the private server health endpoint;
- prompts for `X-Auth` without putting it in shell history;
- creates a wrapper around `mcp-remote`;
- updates `~/.mcp.json` while preserving a backup;
- installs `knowledgeforge-remote` and `kfreport-mcp` for Codex and other
  agent clients.

On Unix the credential file is mode `0600`. On Windows it is stored with
PowerShell CLIXML/DPAPI for the current user. MCP JSON contains only the wrapper
path—not the secret.

## Manual Unix configuration

Keep the secret in `~/.config/knowledgeforge/remote.env` with mode `0600`:

```bash
KNOWLEDGEFORGE_MCP_URL=http://100.115.155.120:8744/mcp
KNOWLEDGEFORGE_X_AUTH_SECRET=<provisioned-out-of-band>
```

Use the installed wrapper in MCP client JSON:

```json
{
  "mcpServers": {
    "knowledgeforge": {
      "command": "/home/you/.local/bin/knowledgeforge-mcp-remote",
      "args": [],
      "description": "KnowledgeForge over private Tailscale MCP"
    }
  }
}
```

Do not paste the secret into `.mcp.json`, agent instructions, logs, or chat.

## Local server configuration

Local clients on the KnowledgeForge host can bypass the remote gateway:

```json
{
  "mcpServers": {
    "knowledgeforge": {
      "command": "npx",
      "args": [
        "-y",
        "mcp-remote",
        "http://127.0.0.1:8743/mcp",
        "--transport",
        "http-only"
      ]
    }
  }
}
```

## Validation

From a tailnet PC:

```bash
tailscale status
curl --fail http://100.115.155.120:8744/auth/health
```

Then restart the MCP-capable agent/client and confirm that KnowledgeForge tools
are listed. A successful health response proves network reachability only; run
an actual read-only MCP query to confirm authentication and upstream behavior.

## Troubleshooting

| Symptom | Check |
|---|---|
| Connection timeout | PC is signed into the correct tailnet; tailnet ACL permits TCP 8744 |
| Connection refused | Gateway service is running and bound to `100.115.155.120:8744` |
| `403 remote_proxy_disabled` | Server must enable authenticated remote MCP for the private gateway |
| Invalid `X-Auth` | Re-provision the secret out of band; do not print it while diagnosing |
| MCP upstream error | Check `knowledgeforge-mcp.service` on the server |
| Public domain works | This is a deployment regression; disable the NPM route immediately |

## Service boundaries

| Service | Bind address |
|---|---|
| REST API | `127.0.0.1:8742` |
| MCP backend | `127.0.0.1:8743` |
| Auth gateway | `100.115.155.120:8744` |

See [Tailscale-private deployment](tailscale-private-deployment.md) for the
server runbook.
