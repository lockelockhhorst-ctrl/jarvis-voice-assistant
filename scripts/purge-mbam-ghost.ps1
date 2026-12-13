$log = "C:\Users\pasca\Documents\jarvis-voice-assistant\mbam-purge.log"
"" | Set-Content $log
"=== Ghost AV registration cleanup ===" | Add-Content $log
$guid = "{0D452135-A081-B000-D6B6-132E52638543}"

# Approach 1: Remove-CimInstance via SecurityCenter2 (selten erlaubt)
try {
    $inst = Get-CimInstance -Namespace root\SecurityCenter2 -ClassName AntiVirusProduct -Filter "displayName='Malwarebytes'"
    if ($inst) {
        Remove-CimInstance -InputObject $inst -ErrorAction Stop
        "Removed via Remove-CimInstance" | Add-Content $log
    }
} catch {
    "Remove-CimInstance failed: $_" | Add-Content $log
}

# Approach 2: Direct registry deletion under Security Center provider
$paths = @(
    "HKLM:\SOFTWARE\Microsoft\Security Center\Provider\Av\$guid",
    "HKLM:\SOFTWARE\WOW6432Node\Microsoft\Security Center\Provider\Av\$guid"
)
foreach ($p in $paths) {
    if (Test-Path $p) {
        try {
            Remove-Item -Path $p -Recurse -Force
            "Deleted registry key: $p" | Add-Content $log
        } catch {
            "Failed to delete $p : $_" | Add-Content $log
        }
    } else {
        "Not present: $p" | Add-Content $log
    }
}

# Verify
"=== After purge ===" | Add-Content $log
Get-CimInstance -Namespace root\SecurityCenter2 -ClassName AntiVirusProduct |
    Select-Object displayName, productState | Format-Table | Out-String | Add-Content $log
