[CmdletBinding()]
param(
    [string]$Endpoint = "http://100.115.155.120:8744/mcp",
    [switch]$SkipTailscale,
    [switch]$SkipHealth,
    [switch]$SkipMcpConfig
)

$ErrorActionPreference = "Stop"
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = Split-Path -Parent $scriptDir
$skillsSource = Join-Path $repoRoot "remote\skills"

try {
    $endpointUri = [Uri]$Endpoint
    $endpointIp = [System.Net.IPAddress]::Parse($endpointUri.Host)
} catch {
    throw "Endpoint must use a literal Tailscale IPv4 address: $Endpoint"
}

$ipBytes = $endpointIp.GetAddressBytes()
if ($endpointUri.Scheme -ne "http" -or $endpointUri.Port -ne 8744 -or
    $ipBytes.Length -ne 4 -or
    $ipBytes[0] -ne 100 -or $ipBytes[1] -lt 64 -or $ipBytes[1] -gt 127 -or
    $endpointUri.AbsolutePath.TrimEnd('/') -ne "/mcp") {
    throw "Endpoint must be a direct Tailscale IPv4 MCP URL, not a public hostname: $Endpoint"
}

foreach ($requiredCommand in @("npx", "tailscale")) {
    if ($requiredCommand -eq "tailscale" -and $SkipTailscale) { continue }
    if (-not (Get-Command $requiredCommand -ErrorAction SilentlyContinue)) {
        throw "Missing required command: $requiredCommand"
    }
}

if (-not $SkipTailscale) {
    & tailscale status --json *> $null
    if ($LASTEXITCODE -ne 0) {
        throw "Tailscale is not connected or authorized on this PC."
    }
}

$healthUrl = "{0}://{1}:{2}/auth/health" -f $endpointUri.Scheme, $endpointUri.Host, $endpointUri.Port
if (-not $SkipHealth) {
    Invoke-WebRequest -UseBasicParsing -Uri $healthUrl -TimeoutSec 8 | Out-Null
}

if ($env:KNOWLEDGEFORGE_X_AUTH_SECRET) {
    $secureSecret = ConvertTo-SecureString $env:KNOWLEDGEFORGE_X_AUTH_SECRET -AsPlainText -Force
} else {
    $secureSecret = Read-Host "KnowledgeForge X-Auth secret" -AsSecureString
}

if ($secureSecret.Length -eq 0) {
    throw "The X-Auth secret cannot be empty."
}

$configDir = if ($env:KNOWLEDGEFORGE_REMOTE_CONFIG_DIR) {
    $env:KNOWLEDGEFORGE_REMOTE_CONFIG_DIR
} else {
    Join-Path $env:USERPROFILE ".config\knowledgeforge"
}
$binDir = if ($env:KNOWLEDGEFORGE_REMOTE_BIN_DIR) {
    $env:KNOWLEDGEFORGE_REMOTE_BIN_DIR
} else {
    Join-Path $env:USERPROFILE ".local\bin"
}
$codexSkillsDir = if ($env:KNOWLEDGEFORGE_CODEX_SKILLS_DIR) {
    $env:KNOWLEDGEFORGE_CODEX_SKILLS_DIR
} else {
    Join-Path $env:USERPROFILE ".codex\skills"
}
$agentSkillsDir = if ($env:KNOWLEDGEFORGE_AGENT_SKILLS_DIR) {
    $env:KNOWLEDGEFORGE_AGENT_SKILLS_DIR
} else {
    Join-Path $env:USERPROFILE ".agents\skills"
}
$mcpConfig = if ($env:KNOWLEDGEFORGE_MCP_CONFIG) {
    $env:KNOWLEDGEFORGE_MCP_CONFIG
} else {
    Join-Path $env:USERPROFILE ".mcp.json"
}

foreach ($directory in @($configDir, $binDir, $codexSkillsDir, $agentSkillsDir)) {
    New-Item -ItemType Directory -Force -Path $directory | Out-Null
}

$credentialPath = Join-Path $configDir "remote-credential.xml"
$remoteConfigPath = Join-Path $configDir "remote.json"
$wrapperPath = Join-Path $binDir "knowledgeforge-mcp-remote.ps1"

$credential = [System.Management.Automation.PSCredential]::new("X-Auth", $secureSecret)
$credential | Export-Clixml -Path $credentialPath -Force
@{ mcpUrl = $Endpoint } | ConvertTo-Json | Set-Content -Path $remoteConfigPath -Encoding UTF8

$wrapper = @'
$ErrorActionPreference = "Stop"
$configDir = if ($env:KNOWLEDGEFORGE_REMOTE_CONFIG_DIR) {
    $env:KNOWLEDGEFORGE_REMOTE_CONFIG_DIR
} else {
    Join-Path $env:USERPROFILE ".config\knowledgeforge"
}
$remoteConfig = Get-Content (Join-Path $configDir "remote.json") -Raw | ConvertFrom-Json
$credential = Import-Clixml (Join-Path $configDir "remote-credential.xml")
$secret = $credential.GetNetworkCredential().Password
if (-not $secret) { throw "KnowledgeForge X-Auth credential is empty." }
& npx -y mcp-remote `
    $remoteConfig.mcpUrl `
    --transport http-only `
    --header "X-Auth: $secret"
exit $LASTEXITCODE
'@
Set-Content -Path $wrapperPath -Value $wrapper -Encoding UTF8

foreach ($skillName in @("knowledgeforge-remote", "kfreport-mcp")) {
    foreach ($skillRoot in @($codexSkillsDir, $agentSkillsDir)) {
        $destination = Join-Path $skillRoot $skillName
        New-Item -ItemType Directory -Force -Path $destination | Out-Null
        Copy-Item -Path (Join-Path $skillsSource "$skillName\*") -Destination $destination -Recurse -Force
    }
}

if (-not $SkipMcpConfig) {
    $mcpParent = Split-Path -Parent $mcpConfig
    if ($mcpParent) { New-Item -ItemType Directory -Force -Path $mcpParent | Out-Null }
    if (Test-Path $mcpConfig) {
        Copy-Item $mcpConfig "$mcpConfig.bak" -Force
        $config = Get-Content $mcpConfig -Raw | ConvertFrom-Json
    } else {
        $config = [PSCustomObject]@{}
    }
    if (-not $config.mcpServers) {
        $config | Add-Member -NotePropertyName mcpServers -NotePropertyValue ([PSCustomObject]@{})
    }
    $serverConfig = [PSCustomObject]@{
        command = "powershell.exe"
        args = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $wrapperPath)
        description = "KnowledgeForge over private Tailscale MCP"
    }
    $config.mcpServers | Add-Member -NotePropertyName knowledgeforge -NotePropertyValue $serverConfig -Force
    $config | ConvertTo-Json -Depth 12 | Set-Content -Path $mcpConfig -Encoding UTF8
}

$env:KNOWLEDGEFORGE_X_AUTH_SECRET = $null
Write-Host "Installed private KnowledgeForge MCP wrapper: $wrapperPath" -ForegroundColor Green
Write-Host "Installed knowledgeforge-remote and kfreport-mcp skills for Codex and agent clients."
if (-not $SkipMcpConfig) {
    Write-Host "Updated MCP config (backup created when a prior file existed): $mcpConfig"
}
Write-Host "Verified tailnet health: $healthUrl"
