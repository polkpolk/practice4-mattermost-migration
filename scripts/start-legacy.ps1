$ErrorActionPreference = 'Stop'
$composeFile = Join-Path $PSScriptRoot '..\legacy\docker-compose.yml'

function Read-HexSecret([string]$Name) {
    $secret = Read-Host $Name -AsSecureString
    $value = [System.Net.NetworkCredential]::new('', $secret).Password
    if ($value -cnotmatch '^[0-9a-f]{32,128}$') {
        throw "$Name must contain 32–128 lowercase hex characters."
    }
    return $value
}

try {
    $env:DB_MYSQL_ROOT_PASSWORD = Read-HexSecret 'DB_MYSQL_ROOT_PASSWORD'
    $env:DB_MYSQL_APP_PASSWORD = Read-HexSecret 'DB_MYSQL_APP_PASSWORD'
    docker compose -f $composeFile up -d --wait --wait-timeout 240
    if ($LASTEXITCODE -ne 0) {
        throw 'Docker Compose failed to start the legacy stack.'
    }
    Write-Host 'Open http://localhost:8065 after Mattermost starts.'
} finally {
    Remove-Item Env:DB_MYSQL_ROOT_PASSWORD, Env:DB_MYSQL_APP_PASSWORD -ErrorAction SilentlyContinue
}
