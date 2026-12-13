# Windows-Speedup: Defender-Exclusions + Memory-Compression aus + Indexing-Trim.
# Muss elevated laufen (Defender + MMAgent brauchen Admin).
$ErrorActionPreference = "Continue"
$log = "C:\Users\pasca\Documents\jarvis-voice-assistant\windows-speedup.log"
"" | Set-Content $log
function Log($m) { "[{0}] {1}" -f (Get-Date -Format HH:mm:ss), $m | Add-Content $log; Write-Output $m }

Log "=== Phase 1: Defender Exclusions ==="
$exclusions = @(
    "E:\SteamLibrary\steamapps\common\Grand Theft Auto V",
    "E:\RAGEMP",
    "C:\Users\pasca\Documents\jarvis-voice-assistant",
    "H:\SteamLibrary"
)
$existing = (Get-MpPreference).ExclusionPath
foreach ($p in $exclusions) {
    if (-not (Test-Path $p)) {
        Log "SKIP $p (existiert nicht)"
        continue
    }
    if ($existing -contains $p) {
        Log "schon gesetzt: $p"
    } else {
        try {
            Add-MpPreference -ExclusionPath $p -ErrorAction Stop
            Log "added: $p"
        } catch {
            Log "FEHLER bei $p : $_"
        }
    }
}

Log ""
Log "=== Phase 2: Memory Compression aus ==="
$mc = (Get-MMAgent).MemoryCompression
Log "Vorher: MemoryCompression = $mc"
try {
    Disable-MMAgent -MemoryCompression -ErrorAction Stop
    Log "Disable-MMAgent OK"
} catch {
    Log "FEHLER: $_"
}
$mc2 = (Get-MMAgent).MemoryCompression
Log "Nachher: MemoryCompression = $mc2"
Log "(Reboot erforderlich damit's wirkt)"

Log ""
Log "=== Phase 3: Indexing aus auf Game-Drives ==="
foreach ($drive in @("E:", "H:")) {
    $vol = Get-CimInstance Win32_Volume -Filter "DriveLetter='$drive'" -ErrorAction SilentlyContinue
    if (-not $vol) { Log "$drive  : Volume nicht gefunden, skip"; continue }
    $before = $vol.IndexingEnabled
    Log "$drive  Vorher IndexingEnabled = $before"
    if ($before -eq $false) { Log "$drive  schon aus, skip"; continue }
    try {
        Set-CimInstance -InputObject $vol -Property @{IndexingEnabled=$false} -ErrorAction Stop
        $vol2 = Get-CimInstance Win32_Volume -Filter "DriveLetter='$drive'"
        Log "$drive  Nachher IndexingEnabled = $($vol2.IndexingEnabled)"
    } catch {
        Log "$drive  FEHLER: $_"
    }
}

Log ""
Log "=== Fertig ==="
Log "Rollback Memory Compression: Enable-MMAgent -MemoryCompression"
Log "Rollback Defender: Remove-MpPreference -ExclusionPath '<pfad>'"
Log "Rollback Indexing: Set-CimInstance ... -Property @{IndexingEnabled=`$true}"
