#Requires -Version 5.1
<#
.SYNOPSIS
    A/B benchmark runner for JiuwenClaw baseline vs JiuwenClaw+OpenViking.

.DESCRIPTION
    Toggles memory.openviking.enabled in config.yaml, starts the AgentServer
    with eval adapter, runs openclaw-eval ingest/qa/judge pipeline, and prints
    a side-by-side comparison.

.PARAMETER Dataset
    Path to the LOCoMo JSON dataset (e.g. ../openclaw-eval/locomo10_small.json).

.PARAMETER Sessions
    Session range for ingest, e.g. "1-4".

.PARAMETER ConfigPath
    Path to JiuwenClaw config.yaml. Default: ~/.jiuwenclaw/config/config.yaml

.PARAMETER OutputDir
    Directory to store benchmark artifacts. Default: ./benchmark_results

.PARAMETER UserUuid
    Optional fixed user UUID for QA phase.

.PARAMETER Python
    Python executable to use. Default: "python"

.PARAMETER BaseUrl
    Eval adapter URL. Default: http://127.0.0.1:18790

.EXAMPLE
    .\benchmark_jiuwen.ps1 -Dataset ..\openclaw-eval\locomo10_small.json -Sessions "1-4"
#>
param(
    [Parameter(Mandatory = $true)]
    [string]$Dataset,

    [string]$Sessions = "1-4",

    [string]$ConfigPath = (Join-Path (Join-Path (Join-Path $env:USERPROFILE ".jiuwenclaw") "config") "config.yaml"),

    [string]$OutputDir = $null,

    [string]$UserUuid = $null,

    [string]$Python = "python",

    [string]$BaseUrl = "http://127.0.0.1:18790"
)

$ErrorActionPreference = "Stop"

# Fix empty $PSScriptRoot when invoked via -File from external shell
if (-not $PSScriptRoot) {
    $PSScriptRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
    if (-not $PSScriptRoot) {
        $PSScriptRoot = (Get-Location).Path
    }
}

# Resolve absolute paths
$Dataset = (Resolve-Path $Dataset).Path
$ConfigPath = (Resolve-Path $ConfigPath).Path
if (-not $OutputDir) {
    $OutputDir = Join-Path (Join-Path (Join-Path $PSScriptRoot "..") "..") "benchmark_results"
}
$OutputDir = (New-Item -ItemType Directory -Force -Path $OutputDir).FullName

$RepoRoot = (Resolve-Path (Join-Path (Join-Path $PSScriptRoot "..") "..")).Path

function Write-Header($text) {
    Write-Host "`n========================================" -ForegroundColor Cyan
    Write-Host $text -ForegroundColor Cyan
    Write-Host "========================================" -ForegroundColor Cyan
}

function Set-OpenVikingEnabled([bool]$enabled) {
    Write-Host "  [config] setting memory.openviking.enabled = $enabled in $ConfigPath"
    $py = @"
import sys
p = sys.argv[1]
v = 'true' if sys.argv[2].lower() == 'true' else 'false'

with open(p, 'r', encoding='utf-8') as f:
    lines = f.readlines()

memory_indent = None
openviking_indent = None
replaced = 0

for i, line in enumerate(lines):
    stripped = line.lstrip()
    indent = len(line) - len(stripped)

    if stripped.startswith('memory:'):
        memory_indent = indent
        continue

    if memory_indent is not None and stripped.startswith('openviking:') and indent > memory_indent:
        openviking_indent = indent
        continue

    if openviking_indent is not None and stripped.startswith('enabled:') and indent > openviking_indent:
        lines[i] = line.split('enabled:')[0] + 'enabled: ' + v + '\n'
        replaced += 1
        break

if replaced == 0:
    print('WARNING: could not find memory.openviking.enabled in config', file=sys.stderr)
    sys.exit(1)

with open(p, 'w', encoding='utf-8') as f:
    f.writelines(lines)
print('replaced', replaced, 'occurrence(s)')
"@
    & $Python -c $py $ConfigPath $enabled
}

function Clear-SessionState() {
    $sessionsDir = Join-Path (Join-Path (Join-Path $env:USERPROFILE ".jiuwenclaw") "agent") "sessions"
    $checkpointDir = Join-Path (Join-Path $env:USERPROFILE ".jiuwenclaw") ".checkpoint"
    if (Test-Path $sessionsDir) {
        Write-Host "  [cleanup] removing $sessionsDir"
        Remove-Item -Recurse -Force $sessionsDir -ErrorAction SilentlyContinue
    }
    if (Test-Path $checkpointDir) {
        Write-Host "  [cleanup] removing $checkpointDir"
        try {
            Remove-Item -Recurse -Force $checkpointDir -ErrorAction Stop
        } catch {
            Write-Warning "Could not remove $checkpointDir; renaming to old_checkpoint instead"
            $oldName = Join-Path (Join-Path $env:USERPROFILE ".jiuwenclaw") (".checkpoint.old_" + [DateTimeOffset]::UtcNow.ToUnixTimeSeconds())
            Move-Item -Path $checkpointDir -Destination $oldName -ErrorAction SilentlyContinue
        }
    }
}

function Wait-ForHealth($url, $timeoutSec = 60) {
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    while ($sw.Elapsed.TotalSeconds -lt $timeoutSec) {
        try {
            $resp = Invoke-RestMethod -Uri $url -TimeoutSec 2 -ErrorAction Stop
            if ($resp.status -eq "ok") {
                return
            }
        } catch {
            Start-Sleep -Milliseconds 500
        }
    }
    throw "Health check failed after ${timeoutSec}s: $url"
}

function Start-AgentServer() {
    $logFile = Join-Path $OutputDir "agentserver_$($global:RunLabel).log"
    $errFile = Join-Path $OutputDir "agentserver_$($global:RunLabel).err.log"
    Write-Host "  [server] starting AgentServer (log: $logFile)"

    $env:JIUWENCLAW_EVAL_ADAPTER = "1"
    $env:JIUWENCLAW_EVAL_ADAPTER_PORT = "18790"
    $env:JIUWENCLAW_EVAL_ADAPTER_HOST = "127.0.0.1"

    $proc = Start-Process -FilePath $Python `
        -ArgumentList "-m", "jiuwenclaw.app_agentserver" `
        -WorkingDirectory $RepoRoot `
        -RedirectStandardOutput $logFile `
        -RedirectStandardError $errFile `
        -WindowStyle Hidden `
        -PassThru

    Start-Sleep -Seconds 2
    return $proc
}

function Stop-AgentServer($proc) {
    if ($proc -and !$proc.HasExited) {
        Write-Host "  [server] stopping AgentServer (PID $($proc.Id))"
        try {
            # /T kills the entire process tree (including OpenViking child process)
            $null = & taskkill /T /F /PID $proc.Id 2>&1
            $proc.WaitForExit(5000) | Out-Null
        } catch {
            Write-Warning "taskkill failed, falling back to Kill(): $_"
            $proc.Kill()
            $proc.WaitForExit(5000) | Out-Null
        }
    }
}

function Parse-IngestTokens($ingestJsonPath) {
    $tokens = @{ input = 0; output = 0; total = 0 }
    if (!(Test-Path $ingestJsonPath)) { return $tokens }
    $data = & $Python -c @"
import json, sys
with open(sys.argv[1], 'r', encoding='utf-8') as f:
    data = json.load(f)
total_in = sum(r.get('usage', {}).get('input_tokens', 0) for r in data)
total_out = sum(r.get('usage', {}).get('output_tokens', 0) for r in data)
total = sum(r.get('usage', {}).get('total_tokens', 0) for r in data)
print(f'{total_in},{total_out},{total}')
"@ $ingestJsonPath
    if ($data -match '^(\d+),(\d+),(\d+)$') {
        $tokens.input = [int]$matches[1]
        $tokens.output = [int]$matches[2]
        $tokens.total = [int]$matches[3]
    }
    return $tokens
}

function Parse-QaTokens($qaSummaryPath) {
    $tokens = @{ input = 0; output = 0; total = 0 }
    if (!(Test-Path $qaSummaryPath)) { return $tokens }
    foreach ($line in (Get-Content $qaSummaryPath)) {
        if ($line -match 'input_tokens:\s*(\d+)') { $tokens.input += [int]$matches[1] }
        if ($line -match 'output_tokens:\s*(\d+)') { $tokens.output += [int]$matches[1] }
        if ($line -match 'total_tokens:\s*(\d+)') { $tokens.total += [int]$matches[1] }
    }
    return $tokens
}

function Parse-CategoryScores($judgePath) {
    $cats = @{}
    if (!(Test-Path $judgePath)) { return $cats }
    $data = & $Python -c @"
import json, sys
with open(sys.argv[1], 'r', encoding='utf-8') as f:
    j = json.load(f)
grades = j.get('grades', [])
cats = {}
for g in grades:
    cat = str(g.get('category', 'unknown'))
    if cat not in cats:
        cats[cat] = {'correct': 0, 'total': 0}
    cats[cat]['total'] += 1
    if g.get('grade'):
        cats[cat]['correct'] += 1
for cat in sorted(cats):
    c = cats[cat]
    print(f'{cat}:{c[\"correct\"]}/{c[\"total\"]}')
"@ $judgePath
    foreach ($line in $data) {
        if ($line -match '^(.*):(\d+)/(\d+)$') {
            $cats[$matches[1]] = @{ correct = [int]$matches[2]; total = [int]$matches[3] }
        }
    }
    return $cats
}

function Run-Benchmark([string]$label, [bool]$ovEnabled) {
    $global:RunLabel = $label
    Write-Header "Benchmark: $label (openviking.enabled=$ovEnabled)"

    Set-OpenVikingEnabled -enabled $ovEnabled
    Clear-SessionState

    $proc = Start-AgentServer
    try {
        Wait-ForHealth "$BaseUrl/health" -timeoutSec 60
        Write-Host "  [server] health OK"

        $ingestOut = Join-Path $OutputDir "${label}_ingest.txt"
        $ingestJson = "$ingestOut.json"
        $qaOut = Join-Path $OutputDir "${label}_qa.txt"
        $judgeOut = Join-Path $OutputDir "${label}_judge.json"

        # Ingest
        Write-Host "  [ingest] running ..."
        $ingestSw = [System.Diagnostics.Stopwatch]::StartNew()
        & $Python (Join-Path $PSScriptRoot "run_benchmark_jiuwen.py") ingest $Dataset --sessions $Sessions --output $ingestOut --base-url $BaseUrl
        if ($LASTEXITCODE -ne 0) { throw "ingest failed" }
        $ingestElapsed = $ingestSw.Elapsed
        Write-Host "  [ingest] elapsed: $($ingestElapsed.ToString('mm\:ss\.fff'))"

        # QA
        Write-Host "  [qa] running ..."
        $qaArgs = @("qa", $Dataset, "--output", $qaOut, "--base-url", $BaseUrl, "--parallel", "1")
        if ($UserUuid) { $qaArgs += @("--user", $UserUuid) }
        $qaSw = [System.Diagnostics.Stopwatch]::StartNew()
        & $Python (Join-Path $PSScriptRoot "run_benchmark_jiuwen.py") @qaArgs
        if ($LASTEXITCODE -ne 0) { throw "qa failed" }
        $qaElapsed = $qaSw.Elapsed
        Write-Host "  [qa] elapsed: $($qaElapsed.ToString('mm\:ss\.fff'))"

        # Judge (optional - requires external LLM API key)
        Write-Host "  [judge] running ..."
        $judgeFailed = $false
        $jsonlPattern = "$qaOut.*.jsonl"
        $jsonlFiles = Get-ChildItem -Path $jsonlPattern -ErrorAction SilentlyContinue
        if ($jsonlFiles) {
            $merged = Join-Path $OutputDir "${label}_qa_merged.jsonl"
            if (Test-Path $merged) { Remove-Item $merged }
            foreach ($f in $jsonlFiles) {
                [System.IO.File]::AppendAllText($merged, [System.IO.File]::ReadAllText($f.FullName))
            }
            & $Python (Join-Path $PSScriptRoot "run_benchmark_jiuwen.py") judge $merged --output $judgeOut
        } else {
            & $Python (Join-Path $PSScriptRoot "run_benchmark_jiuwen.py") judge "$qaOut.json" --output $judgeOut
        }
        if ($LASTEXITCODE -ne 0) {
            Write-Warning "judge failed (likely missing LLM API key); continuing without accuracy scores"
            $judgeFailed = $true
        }

        # Parse results
        $result = @{
            label = $label
            ovEnabled = $ovEnabled
            score = $null
            correct = 0
            total = 0
            qaTokens = @{ input = 0; output = 0; total = 0 }
            ingestTokens = @{ input = 0; output = 0; total = 0 }
            categories = @{}
            ingestSec = [math]::Round($ingestElapsed.TotalSeconds, 1)
            qaSec = [math]::Round($qaElapsed.TotalSeconds, 1)
        }

        if (Test-Path $judgeOut) {
            $judge = Get-Content $judgeOut -Raw | ConvertFrom-Json
            $result.score = $judge.score
            $result.correct = $judge.correct
            $result.total = $judge.total
        }

        $result.ingestTokens = Parse-IngestTokens $ingestJson
        $result.qaTokens = Parse-QaTokens $qaOut
        $result.categories = Parse-CategoryScores $judgeOut

        return $result
    } finally {
        Stop-AgentServer $proc
    }
}

# Main
Write-Host "Repository root: $RepoRoot"
Write-Host "Config path: $ConfigPath"
Write-Host "Output dir: $OutputDir"

$baseline = Run-Benchmark -label "baseline" -ovEnabled $false
$openviking = Run-Benchmark -label "openviking" -ovEnabled $true

Write-Header "Comparison Report"
$fmt = "{0,-12} {1,8} {2,8} {3,10} {4,12} {5,12} {6,10} {7,10}"
Write-Host ($fmt -f "Variant", "Correct", "Total", "Accuracy", "QA_InTok", "QA_OutTok", "Ingest(s)", "QA(s)") -ForegroundColor Yellow
Write-Host ($fmt -f "-------", "-------", "-----", "--------", "--------", "---------", "---------", "------")
foreach ($r in @($baseline, $openviking)) {
    $acc = if ($r.total -gt 0) { "{0:P2}" -f $r.score } else { "N/A" }
    Write-Host ($fmt -f $r.label, $r.correct, $r.total, $acc, $r.qaTokens.input, $r.qaTokens.output, $r.ingestSec, $r.qaSec)
}

Write-Host "`nPer-category accuracy:" -ForegroundColor Yellow
$catKeys = @($baseline.categories.Keys) + @($openviking.categories.Keys) | Sort-Object -Unique
$catFmt = "{0,-8} {1,-12} {2,8} {3,8} {4,10}"
Write-Host ($catFmt -f "Cat", "Variant", "Correct", "Total", "Accuracy") -ForegroundColor Yellow
foreach ($cat in $catKeys) {
    foreach ($r in @($baseline, $openviking)) {
        $c = $r.categories[$cat]
        if ($c) {
            $acc = if ($c.total -gt 0) { "{0:P2}" -f ($c.correct / $c.total) } else { "N/A" }
            Write-Host ($catFmt -f $cat, $r.label, $c.correct, $c.total, $acc)
        }
    }
}

if ($baseline.total -gt 0 -and $openviking.total -gt 0) {
    $accDiff = ($openviking.score - $baseline.score) * 100
    $tokInDiff = $openviking.qaTokens.input - $baseline.qaTokens.input
    $tokOutDiff = $openviking.qaTokens.output - $baseline.qaTokens.output
    Write-Host "`nDelta (OpenViking - Baseline):" -ForegroundColor Green
    Write-Host "  Accuracy delta      : $accDiff percentage points"
    Write-Host "  QA input token delta: $tokInDiff tokens"
    Write-Host "  QA output token delta: $tokOutDiff tokens"
}

Write-Host "`nArtifacts saved to: $OutputDir"
