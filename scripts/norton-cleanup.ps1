# Norton-Vollreinigung. Phase 1: winget uninstall der Restprodukte. Phase 2: Backup
# der verbliebenen Reg-Schluessel, Phase 3: Service stoppen+entfernen, Phase 4:
# Verzeichnisse + Reg-Keys loeschen. Alles geloggt.
$ErrorActionPreference = "Continue"
$root = "C:\Users\pasca\Documents\jarvis-voice-assistant"
$log = "$root\norton-cleanup.log"
$backup = "$root\norton-registry-backup.reg"
"" | Set-Content $log

function Log($msg) {
    $line = "[{0}] {1}" -f (Get-Date -Format HH:mm:ss), $msg
    $line | Add-Content $log
    Write-Output $line
}

# --- Phase 1: winget uninstall der bekannten Norton-Pakete ---
Log "=== Phase 1: winget uninstall ==="
foreach ($id in @("Norton Utilities Ultimate", "Norton Private Browser")) {
    Log "uninstall '$id'..."
    $output = winget uninstall --name $id --silent --accept-source-agreements 2>&1 | Out-String
    Log $output.Trim()
}

# --- Phase 2: Backup der verbleibenden Reg-Schluessel ---
Log "=== Phase 2: Registry backup ==="
$keysToExport = @(
    "HKLM\SOFTWARE\Norton",
    "HKCU\SOFTWARE\Norton"
)
"Windows Registry Editor Version 5.00`r`n" | Set-Content $backup -Encoding Unicode
foreach ($k in $keysToExport) {
    Log "exporting $k"
    $tmp = "$env:TEMP\reg-export-$([guid]::NewGuid()).reg"
    & reg export $k $tmp /y 2>&1 | Out-Null
    if (Test-Path $tmp) {
        $size = (Get-Item $tmp).Length
        Log "  -> $size bytes"
        # Skip header line in append (Windows Registry Editor Version 5.00)
        $content = Get-Content $tmp -Raw
        $content -replace "^Windows Registry Editor Version 5\.00\s*", "" | Add-Content $backup -Encoding Unicode
        Remove-Item $tmp -Force
    } else {
        Log "  -> nicht vorhanden, ueberspringe"
    }
}
Log "Backup geschrieben: $backup"

# --- Phase 3: Service stoppen + entfernen ---
Log "=== Phase 3: Services ==="
$svcNames = @("NortonUtilitiesSvc")
foreach ($s in $svcNames) {
    $svc = Get-Service -Name $s -ErrorAction SilentlyContinue
    if (-not $svc) { Log "$s : nicht vorhanden"; continue }
    Log "$s : stop..."
    Stop-Service -Name $s -Force -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 2
    Log "$s : delete..."
    & sc.exe delete $s 2>&1 | Out-String | ForEach-Object { Log "  $_" }
}

# --- Phase 4: Reg-Keys + Verzeichnisse loeschen ---
Log "=== Phase 4: Loeschen Reg-Keys ==="
foreach ($k in @(
    "HKLM:\SOFTWARE\Norton",
    "HKCU:\SOFTWARE\Norton"
)) {
    if (Test-Path $k) {
        try {
            Remove-Item -Path $k -Recurse -Force -ErrorAction Stop
            Log "geloescht: $k"
        } catch {
            Log "FEHLER bei $k : $_"
        }
    } else {
        Log "nicht vorhanden: $k"
    }
}

Log "=== Phase 4: Loeschen Verzeichnisse ==="
foreach ($d in @(
    "C:\Program Files\Norton",
    "C:\ProgramData\Norton",
    "C:\Program Files (x86)\NortonInstaller",
    "C:\ProgramData\NortonInstaller"
)) {
    if (Test-Path $d) {
        try {
            Remove-Item -Path $d -Recurse -Force -ErrorAction Stop
            Log "geloescht: $d"
        } catch {
            Log "FEHLER bei $d : $_"
        }
    } else {
        Log "nicht vorhanden: $d"
    }
}

Log "=== Fertig ==="
