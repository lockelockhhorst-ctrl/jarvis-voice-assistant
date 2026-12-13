# RageMP Crash-Fix: Client-Cache loeschen + TdrDelay auf 60s.
# Muss elevated laufen wegen Registry-Write unter HKLM.
$ErrorActionPreference = "Continue"
$log = "C:\Users\pasca\Documents\jarvis-voice-assistant\ragemp-fix.log"
"" | Set-Content $log
function Log($m) { "[{0}] {1}" -f (Get-Date -Format HH:mm:ss), $m | Add-Content $log; Write-Output $m }

Log "=== Phase 1: laufende Prozesse stoppen ==="
foreach ($name in @("ragemp_v", "ragemp", "GTA5", "PlayGTAV", "RockstarErrorHandler")) {
    $procs = Get-Process -Name $name -ErrorAction SilentlyContinue
    if ($procs) {
        Log "stoppe $name (PIDs: $($procs.Id -join ','))"
        $procs | Stop-Process -Force -ErrorAction SilentlyContinue
    }
}
Start-Sleep -Seconds 2

Log ""
Log "=== Phase 2: Cache-Verzeichnisse ==="
$rage = "$env:USERPROFILE\Documents\RAGEMP"
if (-not (Test-Path $rage)) {
    Log "RAGEMP-Verzeichnis nicht unter $rage - Skip Cache-Phase"
} else {
    foreach ($sub in @("client_resources", "cache_files", "dumps", "logs")) {
        $p = Join-Path $rage $sub
        if (Test-Path $p) {
            $size = [math]::Round((Get-ChildItem $p -Recurse -File -ErrorAction SilentlyContinue | Measure-Object -Property Length -Sum).Sum / 1MB, 1)
            try {
                Remove-Item -Path $p -Recurse -Force -ErrorAction Stop
                Log "geloescht: $sub ($size MB)"
            } catch {
                Log "FEHLER bei $sub : $_"
            }
        } else {
            Log "nicht vorhanden: $sub"
        }
    }
}

Log ""
Log "=== Phase 3: TdrDelay Registry ==="
$key = "HKLM:\SYSTEM\CurrentControlSet\Control\GraphicsDrivers"
$before = (Get-ItemProperty -Path $key -Name "TdrDelay" -ErrorAction SilentlyContinue).TdrDelay
Log "Vorher TdrDelay: $(if ($null -eq $before) { 'nicht gesetzt (Default 2s)' } else { "$before s" })"
try {
    Set-ItemProperty -Path $key -Name "TdrDelay" -Value 60 -Type DWord -ErrorAction Stop
    Log "TdrDelay = 60s gesetzt"
} catch {
    Log "FEHLER bei TdrDelay-Write: $_"
    Log "(Skript muss als Admin laufen)"
}
$after = (Get-ItemProperty -Path $key -Name "TdrDelay" -ErrorAction SilentlyContinue).TdrDelay
Log "Nachher TdrDelay: $after s"

Log ""
Log "=== Fertig ==="
Log "Naechster Reboot ist erforderlich damit TdrDelay aktiv wird."
Log "Rollback: Set-ItemProperty -Path '$key' -Name TdrDelay -Value 2 -Type DWord"
