$ErrorActionPreference = "Continue"
$log = "C:\Users\pasca\Documents\jarvis-voice-assistant\tcp-fix.log"
"" | Set-Content $log

function Log($m) { "[{0}] {1}" -f (Get-Date -Format HH:mm:ss), $m | Add-Content $log; Write-Output $m }
function Speedtest($label) {
    $url = "https://www.google.com"
    try {
        $sw = [Diagnostics.Stopwatch]::StartNew()
        $r = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 15
        $sw.Stop()
        Log ("$label google.com: {0:N0} ms / {1} bytes" -f $sw.Elapsed.TotalMilliseconds, $r.RawContentLength)
    } catch {
        Log "$label google.com: FAIL $($_.Exception.Message)"
    }
}

Log "=== Vorher ==="
$before = Get-NetTCPSetting -SettingName Internet
Log "CongestionProvider: $($before.CongestionProvider)"
Log "AutoTuningLevelLocal: $($before.AutoTuningLevelLocal)"
Log "MinRto: $($before.MinRto)"
Speedtest "vorher"
Speedtest "vorher (cache warm)"

Log "=== Setze CongestionProvider auf CUBIC (Internet-Default) ==="
try {
    Set-NetTCPSetting -SettingName Internet -CongestionProvider CUBIC -ErrorAction Stop
    Log "OK"
} catch {
    Log "FEHLER: $_"
    Log "Fallback: netsh"
    & netsh int tcp set supplemental Internet congestionprovider=cubic 2>&1 | ForEach-Object { Log "  $_" }
}

# Auch fuer InternetCustom + Datacenter-Templates wenn vorhanden
foreach ($tpl in @("Datacenter","Compat")) {
    try {
        Set-NetTCPSetting -SettingName $tpl -CongestionProvider CUBIC -ErrorAction Stop
        Log "Auch $tpl auf CUBIC"
    } catch {
        Log "$tpl ueberspringen: $_"
    }
}

Log "=== Nachher ==="
$after = Get-NetTCPSetting -SettingName Internet
Log "CongestionProvider: $($after.CongestionProvider)"
Speedtest "nachher"
Speedtest "nachher (cache warm)"

Log "=== Fertig ==="
