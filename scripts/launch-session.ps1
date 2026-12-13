# Murdock Dunkin — Launch Session (Windows)

# Load config
$configPath = Join-Path $PSScriptRoot "..\config.json"
$config = Get-Content $configPath | ConvertFrom-Json

$WORKSPACE_PATH = $config.workspace_path
$SPOTIFY_URI = $config.spotify_track

# Load assemblies
Add-Type -AssemblyName System.Windows.Forms
Add-Type @"
using System;
using System.Runtime.InteropServices;
public class WinPos {
    [DllImport("user32.dll")]
    public static extern bool MoveWindow(IntPtr hWnd, int X, int Y, int W, int H, bool repaint);
    [DllImport("user32.dll")]
    public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
}
"@

function Snap-Window($proc, $x, $y, $w, $h) {
    if ($proc) {
        [WinPos]::ShowWindow($proc.MainWindowHandle, 9) | Out-Null
        Start-Sleep -Milliseconds 200
        [WinPos]::MoveWindow($proc.MainWindowHandle, $x, $y, $w, $h, $true) | Out-Null
    }
}

$screenW = [System.Windows.Forms.Screen]::PrimaryScreen.WorkingArea.Width
$screenH = [System.Windows.Forms.Screen]::PrimaryScreen.WorkingArea.Height
$halfW = [math]::Floor($screenW / 2)
$halfH = [math]::Floor($screenH / 2)

# 1. Start server + Spotify + apps
Start-Process "wt.exe" -ArgumentList "new-tab -d `"$WORKSPACE_PATH`" cmd /k `"python $WORKSPACE_PATH\server.py`"" -WindowStyle Minimized
Start-Process $SPOTIFY_URI
code $WORKSPACE_PATH
foreach ($app in $config.apps) { Start-Process $app }

# 2. Murdock Dunkin Desktop-App: frameless Qt-Fenster + alle Trigger-Threads
#    (Numpad 0 via pynput + Win32, Wake-Word "Murdock", Barge-In). Ersetzt den alten
#    hotkey-daemon.py UND das separate Chrome-Fenster — desktop.py ist beides in einem.
#    Wartet kurz, bis der Server auf 8340 lauscht, sonst zeigt das WebView leere Seite.
$serverReady = $false
for ($i = 0; $i -lt 30; $i++) {
    try { Invoke-WebRequest -Uri "http://127.0.0.1:8340" -UseBasicParsing -TimeoutSec 1 | Out-Null; $serverReady = $true; break } catch { Start-Sleep -Milliseconds 500 }
}
if (-not $serverReady) { Write-Warning "Server auf 8340 nicht erreichbar — desktop.py startet trotzdem" }
Start-Process "pythonw.exe" -ArgumentList "`"$WORKSPACE_PATH\desktop.py`"" -WindowStyle Hidden

# 3. Snap remaining windows (Murdock-Fenster positioniert sich selbst, Screen-Index 1)
Start-Sleep -Seconds 3

$vscode = Get-Process -Name "Code" -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
Snap-Window $vscode 0 0 $halfW $halfH

$obsidian = Get-Process -Name "Obsidian" -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
Snap-Window $obsidian $halfW 0 $halfW $halfH

$spotify = Get-Process -Name "Spotify" -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
Snap-Window $spotify $halfW $halfH $halfW $halfH
