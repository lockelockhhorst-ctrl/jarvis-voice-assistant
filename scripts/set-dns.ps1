$ErrorActionPreference = "Continue"
$log = "C:\Users\pasca\Documents\jarvis-voice-assistant\dns-change.log"
"" | Set-Content $log
function Log($m) { "[{0}] {1}" -f (Get-Date -Format HH:mm:ss), $m | Add-Content $log; Write-Output $m }

$adapters = Get-NetAdapter | Where-Object { $_.Status -eq "Up" -and $_.InterfaceDescription -notlike "*Hyper-V*" -and $_.InterfaceDescription -notlike "*Loopback*" }

Log "=== Vorher ==="
foreach ($a in $adapters) {
    $cur = Get-DnsClientServerAddress -InterfaceIndex $a.InterfaceIndex
    Log "$($a.Name) IPv4: $($cur | Where-Object AddressFamily -eq 2 | Select-Object -ExpandProperty ServerAddresses) | IPv6: $($cur | Where-Object AddressFamily -eq 23 | Select-Object -ExpandProperty ServerAddresses)"
}

Log "=== Setze Cloudflare 1.1.1.1 + 1.0.0.1 (IPv6: 2606:4700:4700::1111/1001) ==="
foreach ($a in $adapters) {
    try {
        Set-DnsClientServerAddress -InterfaceIndex $a.InterfaceIndex -ServerAddresses @("1.1.1.1","1.0.0.1","2606:4700:4700::1111","2606:4700:4700::1001") -ErrorAction Stop
        Log "$($a.Name): OK"
    } catch {
        Log "$($a.Name) FEHLER: $_"
    }
}

Clear-DnsClientCache
ipconfig /flushdns | Out-Null
Log "DNS-Cache geflusht"

Log "=== Nachher ==="
foreach ($a in $adapters) {
    $cur = Get-DnsClientServerAddress -InterfaceIndex $a.InterfaceIndex
    Log "$($a.Name) IPv4: $($cur | Where-Object AddressFamily -eq 2 | Select-Object -ExpandProperty ServerAddresses) | IPv6: $($cur | Where-Object AddressFamily -eq 23 | Select-Object -ExpandProperty ServerAddresses)"
}

Log "=== DNS-Speedtest mit neuem Server ==="
foreach ($d in @("google.com","github.com","spotify.com","twitch.tv","amazon.de")) {
    $t = (Measure-Command { Resolve-DnsName -Name $d -Type A -ErrorAction SilentlyContinue | Out-Null }).TotalMilliseconds
    Log ("{0,-20} {1,6:F0} ms" -f $d, $t)
}

Log "=== Fertig. Rollback bei Bedarf: Set-DnsClientServerAddress -InterfaceIndex <id> -ResetServerAddresses ==="
