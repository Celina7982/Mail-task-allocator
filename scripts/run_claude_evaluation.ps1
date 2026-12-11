# Secure operator-run Haiku evaluation: synthetic data only, one request per case.
[CmdletBinding()]
param(
    [switch]$PlanOnly,
    [ValidateSet('baseline','holdout')][string]$Dataset = 'baseline',
    [decimal]$MaxEstimatedCostUsd = 0
)
$ErrorActionPreference = 'Stop'

$Root = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $Root '.venv\Scripts\python.exe'
$Runner = Join-Path $PSScriptRoot 'evaluate_claude.py'
$DatasetPath = Join-Path (Join-Path $Root 'tests') $(if ($Dataset -eq 'holdout') { 'classification_holdout.json' } else { 'classification_evaluation.json' })
$DatasetInfo = Get-Content -LiteralPath $DatasetPath -Raw | ConvertFrom-Json
$EvaluationCaseCount = @($DatasetInfo.live_evaluation.cases).Count
if (($Dataset -eq 'baseline' -and $EvaluationCaseCount -ne 50) -or
    ($Dataset -eq 'holdout' -and $EvaluationCaseCount -ne 30)) {
    throw 'Selected synthetic evaluation dataset has an unexpected case count.'
}
$Model = 'claude-haiku-5-5'
$InputRate = '0.10'
$OutputRate = '0.50'
$CacheReadRate = '0.01'
$CacheWriteRate = '0.125' # Haiku 5.5 five-minute cache write, USD per MTok
$EvaluationUpperEstimateUsd = [decimal]::Round(0.43 * $EvaluationCaseCount / 50, 2)
$ConfigPath = Join-Path $Root ('.claude-eval-' + [guid]::NewGuid().ToString('N') + '.yaml')
$ProbePath = Join-Path ([IO.Path]::GetTempPath()) ('claude-model-probe-' + [guid]::NewGuid().ToString('N') + '.py')
$ReportDir = Join-Path $Root 'reports'
$ReportPrefix = if ($Dataset -eq 'holdout') { 'claude-haiku-holdout-evaluation-' } else { 'claude-haiku-evaluation-' }
$ReportPath = Join-Path $ReportDir ($ReportPrefix + (Get-Date -Format 'yyyyMMdd-HHmmss') + '.json')
$HadApiKey = $false
$PreviousApiKey = $null
$HadAuthToken = $false
$PreviousAuthToken = $null
$HadBaseUrl = $false
$PreviousBaseUrl = $null
$EnvironmentChanged = $false
$Bstr = [IntPtr]::Zero
$ApiKeyText = $null
$secureKey = $null

if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) { throw 'Development virtualenv Python is missing.' }
if (-not (Test-Path -LiteralPath $Runner -PathType Leaf)) { throw 'Existing evaluation runner is missing.' }
if (-not $PlanOnly -and ($MaxEstimatedCostUsd -lt $EvaluationUpperEstimateUsd -or $MaxEstimatedCostUsd -gt 5)) {
    throw "Live run requires -MaxEstimatedCostUsd between USD $EvaluationUpperEstimateUsd and USD 5.00."
}
if (Test-Path -LiteralPath $ConfigPath) { throw 'Temporary config path collision; rerun.' }

try {
    # Ephemeral, non-secret config; the existing evaluator validates development mode.
    @"
environment: development
ai:
  enabled: true
  model: $Model
  effort: low
"@ | Set-Content -LiteralPath $ConfigPath -Encoding UTF8

    # The existing plan validates all labels and synthetic addresses without API access.
    if ($PlanOnly) {
        & $Python -B $Runner --plan --config $ConfigPath --dataset $DatasetPath
        if ($LASTEXITCODE -ne 0) { throw 'Zero-call evaluation plan failed.' }
        Write-Host "Offline upper estimate: USD $EvaluationUpperEstimateUsd for $EvaluationCaseCount cases; set an explicit cap before live use."
        return
    }

    # Only the live mode snapshots/changes process variables; plan mode never reads credentials.
    $HadApiKey = Test-Path Env:ANTHROPIC_API_KEY
    $PreviousApiKey = $env:ANTHROPIC_API_KEY
    $HadAuthToken = Test-Path Env:ANTHROPIC_AUTH_TOKEN
    $PreviousAuthToken = $env:ANTHROPIC_AUTH_TOKEN
    $HadBaseUrl = Test-Path Env:ANTHROPIC_BASE_URL
    $PreviousBaseUrl = $env:ANTHROPIC_BASE_URL
    $EnvironmentChanged = $true
    $secureKey = Read-Host 'Enter the development Anthropic API key (input is hidden)' -AsSecureString
    if ($secureKey.Length -lt 1) { throw 'No API key entered.' }
    $Bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secureKey)
    $ApiKeyText = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($Bstr)
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($Bstr)
    $Bstr = [IntPtr]::Zero
    $env:ANTHROPIC_API_KEY = $ApiKeyText
    $ApiKeyText = $null
    Remove-Item Env:ANTHROPIC_AUTH_TOKEN -ErrorAction SilentlyContinue
    Remove-Item Env:ANTHROPIC_BASE_URL -ErrorAction SilentlyContinue

    # Read-only Models API request verifies network, credential and model access; no Messages call.
    $probe = @'
import sys
import anthropic
try:
    client = anthropic.Anthropic(max_retries=0, timeout=20.0)
    model = client.models.retrieve("claude-haiku-5-5")
    if model.id != "claude-haiku-5-5":
        raise RuntimeError("unexpected_model_id")
    print("MODEL_ACCESS=PASS model=claude-haiku-5-5")
except Exception as exc:
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    print("MODEL_ACCESS=FAIL exception=" + type(exc).__name__ + " status=" + str(status or "unavailable"))
    sys.exit(1)
'@
    # A temporary source file avoids Windows PowerShell 5.1 native -c quoting loss.
    [IO.File]::WriteAllText($ProbePath,$probe,[Text.Encoding]::ASCII)
    & $Python -B $ProbePath
    if ($LASTEXITCODE -ne 0) { throw 'Anthropic model access check failed; no evaluation messages were sent.' }

    # This is a zero-message-call plan even though the metadata check above succeeded.
    & $Python -B $Runner --plan --config $ConfigPath --dataset $DatasetPath
    if ($LASTEXITCODE -ne 0) { throw 'Zero-call evaluation plan failed.' }

    $MaxCostText = $MaxEstimatedCostUsd.ToString('0.00',[Globalization.CultureInfo]::InvariantCulture)
    Write-Host "Model: $Model; effort: low; cases: $EvaluationCaseCount; planned model calls: $EvaluationCaseCount sequential, no automatic retries."
    Write-Host "Conservative evaluation estimate: about USD $EvaluationUpperEstimateUsd."
    Write-Host 'Estimate assumes each prompt is below 100k tokens, all input is billed at the standard/5-minute-cache-write equivalent, output reaches max_tokens=16000 for all cases, and no batch discount.'
    Write-Host "Local estimated-cost stop: USD $MaxCostText. It stops before the next case after reported usage reaches the cap; one in-flight request may exceed it."
    $projectBudget = Read-Host 'Confirm the Anthropic project/workspace spending limit is set and approved for this USD cap (type SPEND LIMIT SET)'
    if ($projectBudget -cne 'SPEND LIMIT SET') { throw 'Provider spending limit not confirmed; no evaluation messages sent.' }
    $approvalPhrase = "RUN $EvaluationCaseCount SYNTHETIC CASES"
    $approval = Read-Host "Explicitly approve the paid $EvaluationCaseCount-case synthetic run (type $approvalPhrase)"
    if ($approval -cne $approvalPhrase) { throw 'Paid evaluation not approved; no evaluation messages sent.' }

    New-Item -ItemType Directory -Path $ReportDir -Force | Out-Null
    & $Python -B $Runner --confirm-live --config $ConfigPath --dataset $DatasetPath --output $ReportPath `
        --input-rate $InputRate --output-rate $OutputRate `
        --cache-read-rate $CacheReadRate --cache-write-rate $CacheWriteRate `
        --max-estimated-cost $MaxCostText
    if ($LASTEXITCODE -ne 0) { throw 'Evaluation runner returned a failure exit code.' }
    Write-Host "Synthetic evaluation report: $ReportPath"
}
finally {
    if ($Bstr -ne [IntPtr]::Zero) { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($Bstr) }
    $ApiKeyText = $null
    if ($secureKey) { $secureKey.Dispose() }
    if ($EnvironmentChanged) {
        Remove-Item Env:ANTHROPIC_API_KEY -ErrorAction SilentlyContinue
        Remove-Item Env:ANTHROPIC_AUTH_TOKEN -ErrorAction SilentlyContinue
        Remove-Item Env:ANTHROPIC_BASE_URL -ErrorAction SilentlyContinue
        if ($HadApiKey) { $env:ANTHROPIC_API_KEY = $PreviousApiKey }
        if ($HadAuthToken) { $env:ANTHROPIC_AUTH_TOKEN = $PreviousAuthToken }
        if ($HadBaseUrl) { $env:ANTHROPIC_BASE_URL = $PreviousBaseUrl }
    }
    Remove-Variable PreviousApiKey,PreviousAuthToken,PreviousBaseUrl -ErrorAction SilentlyContinue
    if (Test-Path -LiteralPath $ProbePath) { Remove-Item -LiteralPath $ProbePath -Force }
    if (Test-Path -LiteralPath $ConfigPath) { Remove-Item -LiteralPath $ConfigPath -Force }
}
