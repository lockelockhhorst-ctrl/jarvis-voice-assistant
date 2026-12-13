# SysMain deaktivieren + Indizierung auf D:/F:/G: abschalten.
# Muss elevated laufen.
$ErrorActionPreference = "Continue"
$log = "C:\Users\pasca\Documents\jarvis-voice-assistant\disable-sysmain-indexing.log"
"" | Set-Content $log
function Log($m) { "[{0}] {1}" -f (Get-Date -Format HH:mm:ss), $m | Add-Content $log; Write-Output $m }

Log "=== Phase 1: SysMain deaktivieren ==="
try {
    Stop-Service -Name SysMain -Force -ErrorAction Stop
    Set-Service -Name SysMain -StartupType Disabled -ErrorAction Stop
    $svc = Get-Service -Name SysMain
    Log "SysMain Status=$($svc.Status) StartType=$($svc.StartType)"
} catch {
    Log "FEHLER: $_"
}

Log ""
Log "=== Phase 2: Indexing aus auf D:/F:/G: ==="
foreach ($drive in @("D:", "F:", "G:")) {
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
Log "Rollback SysMain: Set-Service SysMain -StartupType Automatic; Start-Service SysMain"
Log "Rollback Indexing: Set-CimInstance ... -Property @{IndexingEnabled=`$true}"
