$ErrorActionPreference = 'Stop'
$root = 'C:\AvemelTracker-Development'
$secretPath = 'C:\ProgramData\AvemelTaskTracker\secrets\GRAPH_CLIENT_SECRET.txt'
$python = Join-Path $root '.venv\Scripts\python.exe'
$script = Join-Path $root 'scripts\validate_crm_delta.py'
$existingMarker = $null
if ($args.Count -gt 0) {
    if ($args.Count -ne 2 -or $args[0] -ne '--existing-marker' -or $args[1] -notmatch '^[a-f0-9]{32}$') {
        throw 'Usage: run_crm_delta_validation.ps1 [--existing-marker <32-character-hex-marker>]'
    }
    $existingMarker = $args[1]
}

if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Development virtual environment not found.' }
if (-not (Test-Path -LiteralPath $script -PathType Leaf)) { throw 'Validation script not found.' }
if (-not (Test-Path -LiteralPath $secretPath -PathType Leaf)) { throw 'Protected Graph credential file is unavailable.' }

$secret = [System.IO.File]::ReadAllText($secretPath)
$secret = $secret.TrimEnd([char[]]"`r`n")
if ([string]::IsNullOrWhiteSpace($secret)) { $secret = $null; throw 'Protected Graph credential file is empty.' }

$env:GRAPH_CLIENT_SECRET = $secret
$env:PYTHONDONTWRITEBYTECODE = '1'
$secret = $null
$exitCode = 1
try {
    Set-Location -LiteralPath $root
    if ($existingMarker) { & $python -B $script --existing-marker $existingMarker }
    else { & $python -B $script }
    $exitCode = $LASTEXITCODE
}
finally {
    Remove-Item Env:\GRAPH_CLIENT_SECRET -ErrorAction SilentlyContinue
    Remove-Item Env:\PYTHONDONTWRITEBYTECODE -ErrorAction SilentlyContinue
}
exit $exitCode
