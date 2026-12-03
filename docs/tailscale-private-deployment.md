# KnowledgeForge Tailscale-Private Deployment

## Supported topology

KnowledgeForge is private to the tailnet:

```text
Tailnet client -> 100.115.155.120:8744 auth gateway
                                  |-> 127.0.0.1:8743 MCP
                                  `-> 127.0.0.1:8742 REST
```

The gateway is not published through Nginx Proxy Manager, Tailscale Funnel,
the server's public IP, or a wildcard bind.

## Deploy

Prerequisites:

- Tailscale is connected on the server.
- The repository has its own `.venv`; never create or recreate `~/.venv`.
- `~/.config/knowledgeforge/secrets.env` exists with mode `0600` and includes
  a strong `KNOWLEDGEFORGE_AUTH_X_AUTH_SECRET`.
- The local REST and MCP services listen on `127.0.0.1:8742` and
  `127.0.0.1:8743`.

Run:

```bash
scripts/deploy-tailscale-private.sh
```

The script discovers the current Tailscale IPv4 address, writes a private
gateway environment file, installs the user service, disables the old public
NPM socket bridge, restarts the gateway, and checks the exact listener.

Authenticated raw MCP is enabled only on this Tailscale-bound gateway so the
remote installer can provide the normal KnowledgeForge tools. Keep a tailnet
ACL restricting TCP 8744 to approved devices/users. Interactive or transitional
clients can use `X-Auth`; fixed stations should use the independently
allowlisted machine-OAuth flow in [fixed-station OAuth](fixed-station-oauth.md).

## Remove the former public route

The retired route used:

- NPM proxy-host id `7` for `ligthwarriorworld.lol`;
- `knowledgeforge-a2a-bridge:8080`;
- `knowledgeforge-auth-gateway-npm-bridge.service`;
- `/home/bsdev/knowledgeforge/run/npm-auth-gateway.sock`.

Removal is complete only when the NPM row is disabled, generated Nginx config
is unloaded, the bridge container is removed, and the user bridge service is
disabled. Preserve a database/config backup until the private endpoint is
verified.

## Verification

On the server:

```bash
tailscale ip -4
ss -ltnp 'sport = :8744'
curl --fail http://100.115.155.120:8744/auth/health
systemctl --user is-enabled knowledgeforge-auth-gateway-npm-bridge.service
docker ps --filter name=knowledgeforge-a2a-bridge
```

Expected:

- exactly `100.115.155.120:8744` listens;
- loopback and public-interface connections to port 8744 fail;
- the health endpoint succeeds through the Tailscale IP;
- the old bridge unit is disabled/inactive;
- no bridge container is present.

Verify the retired public domain from a network that does not resolve routes
through the tailnet. It must not serve KnowledgeForge. DNS may still resolve
until separately retired; the important deployment signal is that NPM has no
enabled KnowledgeForge proxy host/config.

## Remote PCs

Use:

- `scripts/install-remote-client.sh` on Linux/macOS;
- `scripts/install-remote-client.ps1` on Windows.

For fixed unattended stations use `scripts/install-fixed-station.sh` or
`scripts/install-fixed-station.ps1` and complete the server allowlist step.

The installers do not clone the server database or run another KnowledgeForge
engine. They install the private MCP connection and related agent skills so all
tailnet PCs use the one shared KnowledgeForge service.

## Security checks

- No secrets are committed, printed, or stored in MCP JSON.
- The REST and MCP backends remain loopback-only.
- The gateway listener is the Tailscale IP, never `0.0.0.0`.
- The public NPM route and bridge remain disabled.
- Tailscale ACLs and application authentication provide independent access
  gates. Fixed-station OAuth adds an exact machine, app, scope, and peer-IP
  allowlist.
