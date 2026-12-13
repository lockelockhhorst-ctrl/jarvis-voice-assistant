$log = "C:\Users\pasca\Documents\jarvis-voice-assistant\malwarebytes-probe.log"
"" | Set-Content $log
"=== Registry search ===" | Add-Content $log
$keys = @(
    "HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*",
    "HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*"
)
$reg = Get-ItemProperty $keys -ErrorAction SilentlyContinue | Where-Object { $_.DisplayName -like "*Malwarebytes*" }
$reg | Select-Object DisplayName, DisplayVersion, UninstallString, QuietUninstallString, PSChildName | Format-List | Out-String | Add-Content $log

"=== Program Files probe ===" | Add-Content $log
foreach ($base in @("C:\Program Files\Malwarebytes", "C:\Program Files (x86)\Malwarebytes")) {
    if (Test-Path $base) {
        Get-ChildItem $base -Recurse -Filter "*.exe" -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -match "(?i)nins|uninstall|setup|mbsetup" } |
            Select-Object FullName | Out-String | Add-Content $log
    }
}

"=== Service probe ===" | Add-Content $log
Get-Service | Where-Object { $_.Name -like "*Malwarebytes*" -or $_.DisplayName -like "*Malwarebytes*" } |
    Select-Object Name, DisplayName, Status, StartType | Format-Table | Out-String | Add-Content $log
