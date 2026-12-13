# Murdock Dunkin — Stop everything cleanly
$ErrorActionPreference = "SilentlyContinue"

# Kill the desktop window first
Get-Process pythonw -ErrorAction SilentlyContinue | Stop-Process -Force
Get-Process python -ErrorAction SilentlyContinue | Where-Object {
    $_.MainWindowTitle -eq "Murdock Dunkin"
} | Stop-Process -Force

# Free port 8340 (server)
$pids = (Get-NetTCPConnection -LocalPort 8340 -ErrorAction SilentlyContinue).OwningProcess | Select-Object -Unique
foreach ($p in $pids) { if ($p) { Stop-Process -Id $p -Force -ErrorAction SilentlyContinue } }

Write-Output "Murdock stopped."
