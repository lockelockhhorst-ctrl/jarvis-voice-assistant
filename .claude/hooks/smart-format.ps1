# PostToolUse hook (matcher: Edit|MultiEdit)
# Reads JSON from stdin, formats the edited file if a matching formatter is on PATH.
# Conservative: silently skip if the formatter isn't available.

$ErrorActionPreference = 'SilentlyContinue'

try {
    $payload = [Console]::In.ReadToEnd() | ConvertFrom-Json
    $filePath = $payload.tool_input.file_path
    if (-not $filePath -or -not (Test-Path -LiteralPath $filePath -PathType Leaf)) { exit 0 }

    $ext = [IO.Path]::GetExtension($filePath).ToLowerInvariant()

    function Has-Cmd($name) { $null -ne (Get-Command $name -ErrorAction SilentlyContinue) }

    switch ($ext) {
        { @('.js', '.ts', '.jsx', '.tsx', '.json', '.css', '.html', '.md', '.yml', '.yaml') -contains $_ } {
            if (Has-Cmd 'prettier') {
                & prettier --write $filePath 2>$null | Out-Null
            }
        }
        '.py' {
            if (Has-Cmd 'black') {
                & black --quiet $filePath 2>$null | Out-Null
            }
        }
        '.go' {
            if (Has-Cmd 'gofmt') {
                & gofmt -w $filePath 2>$null | Out-Null
            }
        }
        '.rs' {
            if (Has-Cmd 'rustfmt') {
                & rustfmt $filePath 2>$null | Out-Null
            }
        }
    }
} catch { }
exit 0
