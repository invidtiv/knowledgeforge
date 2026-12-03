[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [Guid]$AppId,
    [Guid]$MachineId = [Guid]::Empty,
    [string]$EnrollmentTokenFile,
    [string]$Endpoint = "http://100.115.155.120:8744/mcp",
    [string]$Issuer = "https://shark.babysharks.fyi",
    [switch]$SkipMcpConfig
)

$ErrorActionPreference = "Stop"
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = Split-Path -Parent $scriptDir
$skillsSource = Join-Path $repoRoot "remote\skills"

try {
    $endpointUri = [Uri]$Endpoint
    $endpointIp = [System.Net.IPAddress]::Parse($endpointUri.Host)
    $issuerUri = [Uri]$Issuer
} catch {
    throw "Endpoint or issuer URL is invalid."
}
$ipBytes = $endpointIp.GetAddressBytes()
if ($endpointUri.Scheme -ne "http" -or $endpointUri.Port -ne 8744 -or
    $ipBytes.Length -ne 4 -or $ipBytes[0] -ne 100 -or
    $ipBytes[1] -lt 64 -or $ipBytes[1] -gt 127 -or
    $endpointUri.AbsolutePath.TrimEnd('/') -ne "/mcp") {
    throw "Endpoint must be a direct Tailscale IPv4 MCP URL: $Endpoint"
}
if ($issuerUri.Scheme -ne "https" -or $issuerUri.UserInfo -or
    $issuerUri.Query -or $issuerUri.Fragment) {
    throw "Issuer must be an HTTPS URL without credentials, query, or fragment."
}

foreach ($requiredCommand in @("node", "npx", "tailscale", "icacls")) {
    if (-not (Get-Command $requiredCommand -ErrorAction SilentlyContinue)) {
        throw "Missing required command: $requiredCommand"
    }
}
& tailscale status --json *> $null
if ($LASTEXITCODE -ne 0) { throw "Tailscale is not connected on this station." }
$stationIp = (& tailscale ip -4 | Select-Object -First 1).Trim()
if (-not $stationIp.StartsWith("100.")) { throw "Could not determine the station Tailscale IPv4 address." }
$healthUrl = "{0}://{1}:{2}/auth/health" -f $endpointUri.Scheme, $endpointUri.Host, $endpointUri.Port
Invoke-WebRequest -UseBasicParsing -Uri $healthUrl -TimeoutSec 8 | Out-Null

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

$stateFile = Join-Path $configDir "fixed-station-identity.json"
$registrationFile = Join-Path $configDir "fixed-station-registration.json"
$clientFile = Join-Path $binDir "knowledgeforge-station-oauth-client.mjs"
$wrapperPath = Join-Path $binDir "knowledgeforge-mcp-fixed-station.ps1"
Copy-Item (Join-Path $repoRoot "remote\station-oauth-client.mjs") $clientFile -Force
if (Test-Path -LiteralPath $stateFile -PathType Leaf) {
    $existingIdentity = (& node $clientFile registration $stateFile | ConvertFrom-Json)
    if ($LASTEXITCODE -ne 0) { throw "Could not read the existing station identity." }
    if ($existingIdentity.app_id -ne $AppId.ToString()) {
        throw "Existing station identity belongs to a different OAuth app: $stateFile"
    }
    $MachineId = [Guid]$existingIdentity.machine_id
    Write-Host "Reusing existing fixed-station identity $MachineId"
} else {
    if ($MachineId -eq [Guid]::Empty) { $MachineId = [Guid]::NewGuid() }
    & node $clientFile init $Issuer $AppId.ToString() $MachineId.ToString() $stateFile
    if ($LASTEXITCODE -ne 0) { throw "Could not initialize the station identity." }
}

$existingAccessToken = (& node $clientFile token $stateFile 2>$null)
$identityAlreadyEnrolled = $LASTEXITCODE -eq 0 -and $existingAccessToken
$existingAccessToken = $null
if ($identityAlreadyEnrolled) {
    Write-Host "Fixed-station identity is already enrolled."
} else {
    if ($EnrollmentTokenFile) {
        if (-not (Test-Path -LiteralPath $EnrollmentTokenFile -PathType Leaf)) {
            throw "Enrollment token file was not found: $EnrollmentTokenFile"
        }
        $secureEnrollmentToken = ConvertTo-SecureString ((Get-Content -LiteralPath $EnrollmentTokenFile -Raw).Trim()) -AsPlainText -Force
    } else {
        $secureEnrollmentToken = Read-Host "One-use OAuth enrollment token" -AsSecureString
    }

    $tokenPointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secureEnrollmentToken)
    try {
        $plainEnrollmentToken = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($tokenPointer)
        $startInfo = [System.Diagnostics.ProcessStartInfo]::new()
        $startInfo.FileName = (Get-Command node).Source
        $startInfo.Arguments = '"{0}" enroll "{1}"' -f $clientFile, $stateFile
        $startInfo.RedirectStandardInput = $true
        $startInfo.RedirectStandardOutput = $true
        $startInfo.RedirectStandardError = $true
        $startInfo.UseShellExecute = $false
        $process = [System.Diagnostics.Process]::Start($startInfo)
        $process.StandardInput.WriteLine($plainEnrollmentToken)
        $process.StandardInput.Close()
        $output = $process.StandardOutput.ReadToEnd()
        $errorOutput = $process.StandardError.ReadToEnd()
        $process.WaitForExit()
        if ($process.ExitCode -ne 0) { throw "Station enrollment failed: $errorOutput" }
        Write-Host $output.Trim()
    } finally {
        $plainEnrollmentToken = $null
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($tokenPointer)
        $secureEnrollmentToken.Dispose()
    }
}

$identity = (& node $clientFile registration $stateFile | ConvertFrom-Json)
[PSCustomObject]@{
    machine_id = $identity.machine_id
    app_id = $identity.app_id
    tailscale_ip = $stationIp
} | ConvertTo-Json | ForEach-Object {
    [IO.File]::WriteAllText($registrationFile, "$_`n", [Text.UTF8Encoding]::new($false))
}

$wrapper = @"
`$ErrorActionPreference = "Stop"
`$accessToken = (& node '$clientFile' token '$stateFile').Trim()
if (-not `$accessToken) { throw "OAuth issuer returned an empty access token." }
try {
    & npx -y mcp-remote '$Endpoint' --transport http-only --header "Authorization: Bearer `$accessToken"
    exit `$LASTEXITCODE
} finally {
    `$accessToken = `$null
}
"@
Set-Content -Path $wrapperPath -Value $wrapper -Encoding UTF8

$currentIdentity = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
foreach ($protectedFile in @($stateFile, $registrationFile, $clientFile, $wrapperPath)) {
    & icacls $protectedFile /inheritance:r /grant:r "${currentIdentity}:(F)" *> $null
    if ($LASTEXITCODE -ne 0) { throw "Could not protect station file ACL: $protectedFile" }
}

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
        description = "KnowledgeForge fixed station over private Tailscale MCP"
    }
    $config.mcpServers | Add-Member -NotePropertyName knowledgeforge -NotePropertyValue $serverConfig -Force
    $mcpJson = $config | ConvertTo-Json -Depth 12
    [IO.File]::WriteAllText($mcpConfig, "$mcpJson`n", [Text.UTF8Encoding]::new($false))
}

Write-Host "Fixed-station identity enrolled." -ForegroundColor Green
Write-Host "Registration record (not secret): $registrationFile"
Write-Host "An operator must add that record to the KnowledgeForge server allowlist before MCP access succeeds."
Write-Host "Installed MCP wrapper: $wrapperPath"
