# Read-only scanner. Findet Norton/Symantec-Reste + verwaiste Uninstall-Eintraege.
# Schreibt Report nach orphan-scan.json (strukturiert, fuer spaeteres targeted Remove)
$ErrorActionPreference = "SilentlyContinue"
$report = [ordered]@{
    norton_keys = @()
    norton_services = @()
    norton_filesystem = @()
    orphan_uninstall = @()
}

# 1) Norton/Symantec Schluessel — beide Hives, beide Architekturen
$searchRoots = @(
    "HKLM:\SOFTWARE",
    "HKLM:\SOFTWARE\WOW6432Node",
    "HKCU:\SOFTWARE"
)
foreach ($root in $searchRoots) {
    Get-ChildItem $root -ErrorAction SilentlyContinue | Where-Object {
        $_.PSChildName -match "(?i)^(Norton|Symantec)"
    } | ForEach-Object {
        $report.norton_keys += @{
            path = $_.PSPath -replace "Microsoft.PowerShell.Core\\Registry::", ""
            name = $_.PSChildName
        }
    }
}

# Norton/Symantec Services
Get-Service | Where-Object { $_.Name -match "(?i)norton|symantec" -or $_.DisplayName -match "(?i)norton|symantec" } |
    ForEach-Object {
        $report.norton_services += @{
            name = $_.Name
            display = $_.DisplayName
            status = $_.Status.ToString()
            startType = $_.StartType.ToString()
        }
    }

# Norton-Programmverzeichnisse die noch da sind
foreach ($p in @(
    "C:\Program Files\Norton",
    "C:\Program Files (x86)\Norton",
    "C:\ProgramData\Norton",
    "C:\Program Files\NortonInstaller",
    "C:\Program Files (x86)\NortonInstaller",
    "C:\ProgramData\NortonInstaller",
    "C:\Program Files\Symantec",
    "C:\Program Files (x86)\Symantec"
)) {
    if (Test-Path $p) {
        $sz = (Get-ChildItem $p -Recurse -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum
        $report.norton_filesystem += @{
            path = $p
            size_mb = [math]::Round($sz / 1MB, 1)
        }
    }
}

# 2) Verwaiste Uninstall-Eintraege — UninstallString verweist auf nicht-existente .exe
$uninstallRoots = @(
    "HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall",
    "HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
    "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall"
)
foreach ($root in $uninstallRoots) {
    Get-ChildItem $root -ErrorAction SilentlyContinue | ForEach-Object {
        $props = Get-ItemProperty $_.PSPath -ErrorAction SilentlyContinue
        if (-not $props -or -not $props.UninstallString) { return }
        # Extract executable path from UninstallString — first quoted token or first token
        $u = $props.UninstallString
        $exe = $null
        if ($u -match '^"([^"]+\.exe)"') {
            $exe = $matches[1]
        } elseif ($u -match '^([A-Za-z]:\\[^ ]+\.exe)') {
            $exe = $matches[1]
        } elseif ($u -match '^MsiExec\.exe') {
            return  # MSI uninstall — geht ueber Windows Installer DB, .exe-Test trifft nicht
        }
        if ($exe -and -not (Test-Path $exe)) {
            $report.orphan_uninstall += @{
                path = $_.PSPath -replace "Microsoft.PowerShell.Core\\Registry::", ""
                name = $_.PSChildName
                display_name = $props.DisplayName
                missing_exe = $exe
                full_uninstall_string = $u
            }
        }
    }
}

# Output JSON-Report
$out = "C:\Users\pasca\Documents\jarvis-voice-assistant\orphan-scan.json"
$report | ConvertTo-Json -Depth 6 | Set-Content $out -Encoding UTF8

# Console-Summary
Write-Output "=== Norton/Symantec Reste ==="
Write-Output ("Reg-Schluessel: " + $report.norton_keys.Count)
Write-Output ("Services:       " + $report.norton_services.Count)
Write-Output ("Verzeichnisse:  " + $report.norton_filesystem.Count)
Write-Output ""
Write-Output "=== Verwaiste Uninstall-Eintraege ==="
Write-Output ("Anzahl:         " + $report.orphan_uninstall.Count)
Write-Output ""
Write-Output "Detail-Report: $out"
