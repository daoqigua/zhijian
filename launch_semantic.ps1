param([switch]$NoOpen, [int]$Port = 8391)
$ErrorActionPreference = 'Stop'
$runtimePython = Join-Path $PSScriptRoot '.venv-gpu\Scripts\python.exe'
$formulaPython = Join-Path $PSScriptRoot '.venv-formula\Scripts\python.exe'
$formulaGpuPython = Join-Path $PSScriptRoot '.venv-gpu-formula\Scripts\python.exe'
if (!(Test-Path -LiteralPath $runtimePython)) { throw 'Run setup_semantic.ps1 first.' }
$env:SEMANTIC_PYTHON = $runtimePython
if (Test-Path -LiteralPath $formulaGpuPython) {
    # The GPU formula runtime is opt-in via setup_semantic.ps1 -IncludeFormulaGPU.
    # The worker still pre-checks CUDA and falls back to CPU with a recorded reason.
    $env:ZHIJIAN_FORMULA_PYTHON = $formulaGpuPython
    $env:ZHIJIAN_FORMULA_DEVICE = 'gpu'
    $env:ZHIJIAN_FORMULA_BATCH_SIZE = '8'
} elseif (Test-Path -LiteralPath $formulaPython) {
    $env:ZHIJIAN_FORMULA_PYTHON = $formulaPython
    $env:ZHIJIAN_FORMULA_BATCH_SIZE = '8'
} else {
    Remove-Item Env:ZHIJIAN_FORMULA_PYTHON -ErrorAction SilentlyContinue
}
$serverPath = Join-Path $PSScriptRoot 'app\webui\server.py'
$serverArgs = @($serverPath,'--port',"$Port")
if ($NoOpen) { $serverArgs += '--no-open' }
& $runtimePython @serverArgs
