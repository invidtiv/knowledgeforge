# Fixed-Station OAuth

KnowledgeForge supports a second authentication path for unattended or fixed
remote workstations. It does not replace Telegram/session authentication or
the transitional `X-Auth` path.

The fixed-station path is deliberately narrow:

- it is accepted only for `/mcp`;
- the gateway must be reached through its direct Tailscale IPv4 listener;
- the OAuth issuer signs short-lived ES256 access tokens;
- the token must identify an enrolled machine and application;
- KnowledgeForge independently requires an exact local allowlist match for
  machine UUID, application UUID, required scope, and socket-peer Tailscale IP.

An issuer token by itself is therefore insufficient. Removing or disabling the
local allowlist entry blocks the station immediately, including tokens that
have not yet expired.

## Components

- OAuth issuer: `https://shark.babysharkstech.site`
- private KnowledgeForge MCP: `http://100.115.155.120:8744/mcp`
- required issuer application scope: `knowledgeforge:mcp`
- server allowlist: `~/.config/knowledgeforge/fixed-stations.json` (mode `0600`)
- Linux/macOS installer: `scripts/install-fixed-station.sh`
- Windows installer: `scripts/install-fixed-station.ps1`

Remote stations can download a checksum-protected installer bundle from the
tailnet-only [station-kit server](station-kit-download-server.md) at
`http://100.115.155.120:8750/`. Enrollment tokens remain out-of-band and are
never served there.

The currently provisioned `KnowledgeForge Fixed Stations` issuer application
UUID is `510126d0-37e8-4ef5-9b37-2cbf7bf9c455`. This identifier is not a
credential; every station still needs its own one-use enrollment token.

The station generates its P-256 private key locally. The private key and
one-use enrollment token must never be copied into chat, tickets, logs, MCP
JSON, or the server allowlist.

## 1. Create the issuer application once

On the OAuth server, create a dedicated application. Do not reuse an
application with broader scopes.

```bash
cd /home/bsdev/BS/oauth
APP_UUID=$(node -e 'process.stdout.write(crypto.randomUUID())')
docker compose exec -T postgres psql -U oidc -d oidc \
  -c "INSERT INTO apps (app_uuid, name, allowed_scopes) VALUES ('$APP_UUID'::uuid, 'KnowledgeForge Fixed Stations', ARRAY['knowledgeforge:mcp']);"
printf '%s\n' "$APP_UUID"
```

The application UUID is an identifier, not a secret. Record it in the private
operator runbook.

## 2. Mint a one-use enrollment token

For each station, mint a new short-lived token using the issuer's existing
admin procedure:

```bash
cd /home/bsdev/BS/oauth
set -a
. ./.env
set +a
npm run --silent mint-enrollment-token -- "$APP_UUID" 600 \
  > /path/to/protected/enrollment-token
chmod 600 /path/to/protected/enrollment-token
```

Transfer that file out of band to only the target station. Delete it after a
successful enrollment. Never pass the token as a command-line argument.

## 3. Enroll the station

Linux or macOS, from a KnowledgeForge checkout or installer bundle:

```bash
scripts/install-fixed-station.sh \
  --app-id "$APP_UUID" \
  --enrollment-token-file /path/to/protected/enrollment-token
```

Windows PowerShell:

```powershell
.\scripts\install-fixed-station.ps1 `
  -AppId $AppUuid `
  -EnrollmentTokenFile C:\Protected\enrollment-token
```

The installer checks Tailscale and server health, generates the station key,
enrolls the machine, installs the two remote skills, configures the MCP
wrapper, and writes a non-secret registration record:

- Linux/macOS: `~/.config/knowledgeforge/fixed-station-registration.json`
- Windows: `%USERPROFILE%\.config\knowledgeforge\fixed-station-registration.json`

The wrapper obtains a new short-lived access token whenever the MCP client
starts. There is no shared KnowledgeForge password on the station.

## 4. Allow the station on the server

Copy only the three non-secret values from the registration record. On the
KnowledgeForge server:

```bash
scripts/manage-fixed-station.py add \
  --machine-id MACHINE_UUID \
  --app-id APP_UUID \
  --tailscale-ip STATION_TAILSCALE_IP \
  --label office-workstation-01
```

No service restart is needed; the gateway reloads the allowlist when the file
changes. Confirm that the MCP client can initialize, then inspect the local
gateway audit without exposing tokens:

```bash
curl --fail http://100.115.155.120:8744/auth/health
sqlite3 -readonly ~/.local/share/knowledgeforge/auth_sessions.sqlite3 \
  "SELECT event, client_ip, detail FROM audit_log WHERE event LIKE 'station_oauth_%' ORDER BY ts DESC LIMIT 20;"
```

The gateway intentionally has no loopback listener. Its HTTP audit endpoint is
local-only, so operators inspect the same append-only SQLite audit directly on
the server.

## Disable, revoke, and rotate

For immediate containment, disable the local entry first:

```bash
scripts/manage-fixed-station.py disable --machine-id MACHINE_UUID --app-id APP_UUID
```

Then revoke the machine at the issuer so it cannot mint new tokens:

```bash
curl --fail --request POST \
  --header "Authorization: Bearer $ADMIN_API_KEY" \
  "http://127.0.0.1:3000/machines/MACHINE_UUID/revoke"
```

If the station is decommissioned, use `remove` instead of `disable` and delete
its local private-key state. If its Tailscale IP changes, remove and re-add the
station with the verified new address. If its private key may be compromised,
revoke it and enroll a new machine UUID; do not copy the old identity file.

## Security boundaries

- Tailscale ACLs should restrict TCP 8744 to approved device groups.
- Forwarding headers never determine a fixed station's IP; the gateway uses
  the actual socket peer.
- JWKS is fetched locally from the issuer service, while token `iss` is still
  checked against the public HTTPS issuer URL.
- Only ES256 is accepted. Issuer, audience, expiry, issued-at, subject, role,
  app, machine, scope, key ID, and local allowlist are all validated.
- Invalid bearer tokens do not fall back to `X-Auth`.
- Fixed-station tokens cannot call `/api`, `/auth`, GPT wrappers, or A2A paths.
