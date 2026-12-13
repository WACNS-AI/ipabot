# Local check on Windows: unit tests and the bot smoke test, in a git-ignored .venv.
# Run from anywhere:
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts/check.ps1
# Needs Python 3.11+ on PATH (python or the py launcher). Works in Windows PowerShell 5.1 and pwsh.
# Exit code: 0 when everything passed, 1 otherwise.

$Repo = Split-Path -Parent $PSScriptRoot
$Venv = Join-Path $Repo '.venv'
$Py = Join-Path $Venv 'Scripts\python.exe'
$AiogramVersion = '3.34.0'
$Aiogram = "aiogram==$AiogramVersion"
$env:PYTHONIOENCODING = 'utf-8'

function Find-Python {
    foreach ($cand in @(@('py', '-3'), @('python'))) {
        $exe = $cand[0]
        if (Get-Command $exe -ErrorAction SilentlyContinue) {
            $rest = @($cand | Select-Object -Skip 1)
            & $exe @rest -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>$null
            if ($LASTEXITCODE -eq 0) { return ,$cand }
        }
    }
    return $null
}

if (-not (Test-Path $Py)) {
    $base = Find-Python
    if ($null -eq $base) {
        Write-Host 'check: FAILED - no Python 3.11+ found (python or py -3)'
        exit 1
    }
    Write-Host "== creating .venv"
    $exe = $base[0]
    $rest = @($base | Select-Object -Skip 1)
    & $exe @rest -m venv $Venv
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $Py)) {
        Write-Host 'check: FAILED - could not create .venv'
        exit 1
    }
}

# The wanted version goes in as its own argument: Windows PowerShell 5.1 strips double quotes
# embedded in a native program's arguments, so a quoted "3.34.0" inside -c would not survive.
& $Py -c 'import aiogram, sys; sys.exit(0 if aiogram.__version__ == sys.argv[1] else 1)' $AiogramVersion 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "== installing $Aiogram into .venv"
    & $Py -m pip install --quiet --disable-pip-version-check $Aiogram
    if ($LASTEXITCODE -ne 0) {
        Write-Host 'check: FAILED - pip install aiogram'
        exit 1
    }
}

Push-Location $Repo
try {
    Write-Host '== unit tests'
    & $Py -m unittest discover -s tests -t .
    $unit = $LASTEXITCODE
    Write-Host '== bot smoke test'
    & $Py tests/smoke_bot.py .
    $smoke = $LASTEXITCODE
} finally {
    Pop-Location
}

$unitTxt = 'FAIL'
if ($unit -eq 0) { $unitTxt = 'ok' }
$smokeTxt = 'FAIL'
if ($smoke -eq 0) { $smokeTxt = 'ok' }
if ($unit -eq 0 -and $smoke -eq 0) {
    Write-Host "check: PASS (unit $unitTxt, smoke $smokeTxt)"
    exit 0
}
Write-Host "check: FAILED (unit $unitTxt, smoke $smokeTxt)"
exit 1
