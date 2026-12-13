# Murdock Dunkin — Silent Autostart
# Starts the FastAPI server, waits for it to come up, then opens the transparent Qt desktop window.
# Designed to be triggered by Windows Task Scheduler at user logon.

$ErrorActionPreference = "SilentlyContinue"

$root = Split-Path -Parent $PSScriptRoot
$python = "C:\Users\pasca\AppData\Local\Programs\Python\Python312\pythonw.exe"
if (-not (Test-Path $python)) { $python = "pythonw" }

# Avoid running multiple instances: only block if something is actively LISTENING.
$existing = Get-NetTCPConnection -LocalPort 8340 -State Listen -ErrorAction SilentlyContinue
if ($existing) { exit 0 }

# Start server (hidden, no console window thanks to pythonw)
# Redirect stderr to a log so silent pythonw crashes can be diagnosed.
Start-Process -FilePath $python `
    -ArgumentList "`"$root\server.py`"" `
    -WorkingDirectory $root `
    -WindowStyle Hidden `
    -RedirectStandardError "$root\server-stderr.log" `
    -RedirectStandardOutput "$root\server-stdout.log"

# Wait until the server is reachable on port 8340 (max ~30s)
$deadline = (Get-Date).AddSeconds(30)
do {
    Start-Sleep -Milliseconds 500
    $ready = Get-NetTCPConnection -LocalPort 8340 -State Listen -ErrorAction SilentlyContinue
} while (-not $ready -and (Get-Date) -lt $deadline)

# Start the transparent Qt desktop window
# (Whisper STT + global Numpad 0 hotkey are integrated in desktop.py — no separate daemon.)
Start-Process -FilePath $python `
    -ArgumentList "`"$root\desktop.py`"" `
    -WorkingDirectory $root `
    -WindowStyle Hidden
