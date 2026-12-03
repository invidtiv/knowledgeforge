# Tailscale Station-Kit Download Server

The station-kit server distributes the remote KnowledgeForge installers,
OAuth helper, MCP wrapper template, and agent skills to PCs already connected
to the tailnet.

Base URL:

```text
http://100.115.155.120:8750/
```

The service binds only to the server's Tailscale IPv4 address. It has no
public hostname, TLS termination, upload route, directory listing, or
arbitrary file access. HTTP is carried inside the encrypted Tailscale tunnel.

## Downloads

| Path | Purpose |
|---|---|
| `/knowledgeforge-station-kit.tar.gz` | Linux/macOS bundle |
| `/knowledgeforge-station-kit.tar.gz.sha256` | Linux/macOS checksum |
| `/knowledgeforge-station-kit.zip` | Windows bundle |
| `/knowledgeforge-station-kit.zip.sha256` | Windows checksum |
| `/manifest.json` | Per-bundle and per-file SHA-256 manifest |
| `/healthz` | Service health |

The bundle contains no enrollment token, OAuth access token, `X-Auth` secret,
private key, environment file, or station allowlist. Enrollment credentials
must still be delivered separately through the operator's protected channel.

## Linux/macOS download

```bash
mkdir -p knowledgeforge-download
cd knowledgeforge-download
curl --fail --show-error --remote-name \
  http://100.115.155.120:8750/knowledgeforge-station-kit.tar.gz
curl --fail --show-error --remote-name \
  http://100.115.155.120:8750/knowledgeforge-station-kit.tar.gz.sha256
sha256sum --check knowledgeforge-station-kit.tar.gz.sha256
tar -xzf knowledgeforge-station-kit.tar.gz
cd knowledgeforge-station-kit
```

On macOS use this verification command if GNU `sha256sum` is unavailable:

```bash
shasum -a 256 -c knowledgeforge-station-kit.tar.gz.sha256
```

Then enroll a fixed station:

```bash
scripts/install-fixed-station.sh \
  --app-id 510126d0-37e8-4ef5-9b37-2cbf7bf9c455
```

## Windows PowerShell download

```powershell
$Base = "http://100.115.155.120:8750"
Invoke-WebRequest "$Base/knowledgeforge-station-kit.zip" -OutFile knowledgeforge-station-kit.zip
Invoke-WebRequest "$Base/knowledgeforge-station-kit.zip.sha256" -OutFile knowledgeforge-station-kit.zip.sha256
$Expected = (Get-Content knowledgeforge-station-kit.zip.sha256).Split()[0].ToLowerInvariant()
$Actual = (Get-FileHash knowledgeforge-station-kit.zip -Algorithm SHA256).Hash.ToLowerInvariant()
if ($Actual -ne $Expected) { throw "KnowledgeForge station-kit checksum mismatch" }
Expand-Archive knowledgeforge-station-kit.zip -DestinationPath . -Force
Set-Location knowledgeforge-station-kit
.\scripts\install-fixed-station.ps1 `
  -AppId 510126d0-37e8-4ef5-9b37-2cbf7bf9c455
```

The installer prompts for the one-use enrollment token unless a protected token
file is supplied. After enrollment, send only the generated non-secret
registration record to the KnowledgeForge operator for allowlisting.

## Server deployment

```bash
scripts/deploy-station-kit-server.sh
```

The archives are built in memory when the service starts. Run the deployment
script again after changing an installer, helper, skill, or bundled document so
new downloads and checksums reflect the updated files.

Verification:

```bash
systemctl --user status knowledgeforge-station-kit.service
ss -ltnp 'sport = :8750'
curl --fail http://100.115.155.120:8750/healthz
curl --fail http://100.115.155.120:8750/manifest.json
```

Expected listener: exactly `100.115.155.120:8750`. Unknown paths return 404,
and methods other than GET or HEAD return 405. The service also applies a small
per-peer rate limit and standard content hardening headers.
