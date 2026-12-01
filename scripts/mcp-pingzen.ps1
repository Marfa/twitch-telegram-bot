# Stdio bridge to PingZen MCP (Python HTTP proxy + API key file).
# Avoids Cursor HTTP empty-Bearer → OAuth 405 / -32000 and mcp-remote OAuth hang.
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$Hdr = Join-Path $Root ".cursor\mcp-pingzen.headers"
$PyScript = Join-Path $Root "scripts\mcp_pingzen_stdio.py"

if (-not (Test-Path $Hdr)) {
    $token = $env:PINGZEN_MCP_TOKEN
    if ([string]::IsNullOrWhiteSpace($token) -and (Test-Path (Join-Path $Root ".cursor\mcp-env.local.ps1"))) {
        . (Join-Path $Root ".cursor\mcp-env.local.ps1")
        $token = $env:PINGZEN_MCP_TOKEN
    }
    if ([string]::IsNullOrWhiteSpace($token) -and (Get-Command dotenvx -ErrorAction SilentlyContinue)) {
        Remove-Item -Path Env:PINGZEN_MCP_TOKEN -ErrorAction SilentlyContinue
        $token = (& dotenvx get PINGZEN_MCP_TOKEN -f (Join-Path $Root ".env") 2>$null | Out-String).Trim()
    }
    if ([string]::IsNullOrWhiteSpace($token)) {
        Write-Error "mcp-pingzen: missing PINGZEN_MCP_TOKEN - run scripts\sync-cursor-mcp-env.ps1"
        exit 1
    }
    New-Item -ItemType Directory -Force -Path (Join-Path $Root ".cursor") | Out-Null
    Set-Content -Path $Hdr -Value "Authorization: Bearer $token" -Encoding ascii
}

$py = $null
foreach ($c in @("python3", "python", "py")) {
    if (Get-Command $c -ErrorAction SilentlyContinue) { $py = $c; break }
}
if (-not $py) {
    Write-Error "mcp-pingzen: python3/python not found"
    exit 1
}

& $py $PyScript
exit $LASTEXITCODE
