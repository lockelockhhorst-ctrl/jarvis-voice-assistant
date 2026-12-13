$ErrorActionPreference = "Continue"
$log = "C:\Users\pasca\Documents\jarvis-voice-assistant\network-throttle-fix.log"
"" | Set-Content $log
function Log($m) { "[{0}] {1}" -f (Get-Date -Format HH:mm:ss), $m | Add-Content $log; Write-Output $m }

Log "=== Vorher ==="
$key = "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Multimedia\SystemProfile"
$nti = (Get-ItemProperty -Path $key -Name "NetworkThrottlingIndex" -ErrorAction SilentlyContinue).NetworkThrottlingIndex
Log "NetworkThrottlingIndex: 0x$('{0:X}' -f $nti)"

Get-NetAdapterAdvancedProperty -Name "Ethernet" -ErrorAction SilentlyContinue |
    Where-Object { $_.DisplayName -match "(?i)green|recv segment|interrupt-moderation|interrupt moderation" } |
    ForEach-Object { Log ("  {0,-50} = {1}" -f $_.DisplayName, $_.DisplayValue) }

Log ""
Log "=== Single-Stream Speedtest VORHER ==="
$url = "https://speed.cloudflare.com/__down?bytes=26214400"
$tmp = "$env:TEMP\sp-before.bin"
$sw = [Diagnostics.Stopwatch]::StartNew()
try {
    Invoke-WebRequest -Uri $url -OutFile $tmp -UseBasicParsing -TimeoutSec 60
    $sw.Stop()
    $sz = (Get-Item $tmp).Length
    Log ("VORHER {0:N1} MB in {1:N2}s = {2:N1} Mbit/s" -f ($sz/1MB), $sw.Elapsed.TotalSeconds, ($sz*8/1MB/$sw.Elapsed.TotalSeconds))
    Remove-Item $tmp -Force
} catch { Log "Speedtest vorher: $($_.Exception.Message)" }

Log ""
Log "=== 1) NetworkThrottlingIndex auf 0xFFFFFFFF ==="
try {
    Set-ItemProperty -Path $key -Name "NetworkThrottlingIndex" -Value 0xFFFFFFFF -Type DWord -ErrorAction Stop
    Log "OK"
} catch { Log "FEHLER: $_" }

Log "=== 2) Green Ethernet deaktivieren ==="
try {
    Set-NetAdapterAdvancedProperty -Name "Ethernet" -DisplayName "Green-Ethernet" -DisplayValue "Deaktiviert" -ErrorAction Stop
    Log "OK"
} catch { Log "FEHLER: $_" }

Log "=== 3) Receive Segment Coalescing (v4 + v6) aktivieren ==="
foreach ($name in @("Recv Segment Coalescing (IPv4)", "Recv Segment Coalescing (IPv6)")) {
    try {
        Set-NetAdapterAdvancedProperty -Name "Ethernet" -DisplayName $name -DisplayValue "Aktiviert" -ErrorAction Stop
        Log "  $name : OK"
    } catch { Log "  $name : FEHLER $_" }
}

Log "=== 4) Interrupt-Moderation aktivieren ==="
try {
    Set-NetAdapterAdvancedProperty -Name "Ethernet" -DisplayName "Interrupt-Moderation" -DisplayValue "Enabled" -ErrorAction Stop
    Log "OK"
} catch {
    Log "Versuche 'Aktiviert' (deutsche Variante)..."
    try {
        Set-NetAdapterAdvancedProperty -Name "Ethernet" -DisplayName "Interrupt-Moderation" -DisplayValue "Aktiviert" -ErrorAction Stop
        Log "OK"
    } catch { Log "FEHLER: $_" }
}

Start-Sleep 3

Log ""
Log "=== Nachher ==="
$nti2 = (Get-ItemProperty -Path $key -Name "NetworkThrottlingIndex" -ErrorAction SilentlyContinue).NetworkThrottlingIndex
Log "NetworkThrottlingIndex: 0x$('{0:X}' -f $nti2)"
Get-NetAdapterAdvancedProperty -Name "Ethernet" -ErrorAction SilentlyContinue |
    Where-Object { $_.DisplayName -match "(?i)green|recv segment|interrupt-moderation|interrupt moderation" } |
    ForEach-Object { Log ("  {0,-50} = {1}" -f $_.DisplayName, $_.DisplayValue) }

Log ""
Log "=== Single-Stream Speedtest NACHHER ==="
$tmp = "$env:TEMP\sp-after.bin"
$sw = [Diagnostics.Stopwatch]::StartNew()
try {
    Invoke-WebRequest -Uri $url -OutFile $tmp -UseBasicParsing -TimeoutSec 60
    $sw.Stop()
    $sz = (Get-Item $tmp).Length
    Log ("NACHHER {0:N1} MB in {1:N2}s = {2:N1} Mbit/s" -f ($sz/1MB), $sw.Elapsed.TotalSeconds, ($sz*8/1MB/$sw.Elapsed.TotalSeconds))
    Remove-Item $tmp -Force
} catch { Log "Speedtest nachher: $($_.Exception.Message)" }

Log ""
Log "=== Rollback Hint ==="
Log "Reset auf NIC-Defaults: Reset-NetAdapterAdvancedProperty -Name 'Ethernet' -DisplayName '*'"
Log "NetworkThrottlingIndex: Set-ItemProperty -Path '$key' -Name NetworkThrottlingIndex -Value 10 -Type DWord"
