# PreToolUse hook (matcher: Edit|MultiEdit)
# Reads JSON from stdin, copies the target file to .backups/ before edit.

$ErrorActionPreference = 'SilentlyContinue'

try {
    $payload = [Console]::In.ReadToEnd() | ConvertFrom-Json
    $filePath = $payload.tool_input.file_path
    if (-not $filePath -or -not (Test-Path -LiteralPath $filePath -PathType Leaf)) { exit 0 }

    $projectDir = if ($env:CLAUDE_PROJECT_DIR) { $env:CLAUDE_PROJECT_DIR } else { (Get-Location).Path }
    $backupDir = Join-Path $projectDir '.backups'
    if (-not (Test-Path $backupDir)) { New-Item -ItemType Directory -Path $backupDir | Out-Null }

    $stamp = Get-Date -Format 'yyyyMMdd_HHmmss'
    $name = [IO.Path]::GetFileName($filePath)
    Copy-Item -LiteralPath $filePath -Destination (Join-Path $backupDir "$name.$stamp.bak") -Force
} catch { }
exit 0
