# Respaldo diario automatico de PostgreSQL para Jardines de la Costa ERP
# Guarda los respaldos en instance\backups (sincronizado con OneDrive) y retiene los ultimos 30 dias.

$ErrorActionPreference = "Stop"

$ProjectDir = Split-Path -Parent $PSScriptRoot
$EnvFile = Join-Path $ProjectDir ".env"
$BackupDir = Join-Path $ProjectDir "instance\backups"
$LogFile = Join-Path $BackupDir "backup.log"

New-Item -ItemType Directory -Force -Path $BackupDir | Out-Null

function Write-Log($msg) {
    $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content -Path $LogFile -Value "[$ts] $msg" -Encoding UTF8
}

try {
    if (-not (Test-Path $EnvFile)) {
        throw "No se encontro el archivo .env en $ProjectDir"
    }

    $dbUrl = ""
    foreach ($line in Get-Content $EnvFile) {
        if ($line -match '^\s*DATABASE_URL\s*=\s*(.+?)\s*$') {
            $dbUrl = $matches[1].Trim('"').Trim("'")
            break
        }
    }
    if (-not $dbUrl) {
        throw "DATABASE_URL no esta definida en .env"
    }

    $pgDump = "C:\Users\Acer\PostgreSQL\pgsql\bin\pg_dump.exe"
    if (-not (Test-Path $pgDump)) {
        $cmd = Get-Command pg_dump -ErrorAction SilentlyContinue
        if ($cmd) { $pgDump = $cmd.Source } else { throw "No se encontro pg_dump.exe" }
    }

    $stamp = Get-Date -Format "yyyyMMdd_HHmmss"
    $sqlPath = Join-Path $BackupDir "jardines_pg_$stamp.sql"
    $zipPath = Join-Path $BackupDir "jardines_pg_$stamp.zip"

    & $pgDump "--dbname=$dbUrl" "--format=plain" "--no-owner" "--no-privileges" "--file=$sqlPath"
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $sqlPath)) {
        throw "pg_dump fallo con codigo $LASTEXITCODE"
    }

    Compress-Archive -Path $sqlPath -DestinationPath $zipPath -Force
    Remove-Item $sqlPath -Force

    # Retencion de 30 dias
    $cutoff = (Get-Date).AddDays(-30)
    Get-ChildItem -Path $BackupDir -Filter "jardines_pg_*.zip" | Where-Object { $_.LastWriteTime -lt $cutoff } | Remove-Item -Force -ErrorAction SilentlyContinue

    $sizeKb = [Math]::Round((Get-Item $zipPath).Length / 1KB, 1)
    Write-Log "OK: Respaldo creado -> $zipPath ($sizeKb KB)"
    Write-Output "Respaldo creado: $zipPath ($sizeKb KB)"
}
catch {
    Write-Log "ERROR: $($_.Exception.Message)"
    throw
}
