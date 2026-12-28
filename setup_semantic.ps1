param([string]$Python = 'python', [switch]$SkipModels, [switch]$IncludeFormulaGPU)
$ErrorActionPreference = 'Stop'
$projectRoot = $PSScriptRoot
$runtimePython = Join-Path $projectRoot '.venv-gpu\Scripts\python.exe'
$formulaPython = Join-Path $projectRoot '.venv-formula\Scripts\python.exe'
$formulaGpuPython = Join-Path $projectRoot '.venv-gpu-formula\Scripts\python.exe'
function Run-Python([string[]]$Arguments) {
    & $runtimePython @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Python command failed with exit code $LASTEXITCODE" }
}
function Run-FormulaPython([string[]]$Arguments) {
    & $formulaPython @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Formula Python command failed with exit code $LASTEXITCODE" }
}
function Run-GpuFormulaPython([string[]]$Arguments) {
    & $formulaGpuPython @Arguments
    if ($LASTEXITCODE -ne 0) { throw "GPU formula Python command failed with exit code $LASTEXITCODE" }
}
if (!(Test-Path -LiteralPath $runtimePython)) {
    & $Python -m venv (Join-Path $projectRoot '.venv-gpu')
    if ($LASTEXITCODE -ne 0) { throw 'Python 3.11 or newer is required' }
}
if (!(Test-Path -LiteralPath $formulaPython)) {
    & $Python -m venv (Join-Path $projectRoot '.venv-formula')
    if ($LASTEXITCODE -ne 0) { throw 'Python 3.11 or newer is required for the formula runtime' }
}
if ($IncludeFormulaGPU -and !(Test-Path -LiteralPath $formulaGpuPython)) {
    & $Python -m venv (Join-Path $projectRoot '.venv-gpu-formula')
    if ($LASTEXITCODE -ne 0) { throw 'Python 3.11 or newer is required for the GPU formula runtime' }
}
# Older experiments added a .pth that made the formula process import
# Torch/PaddleX from the GPU environment. Keep the two runtimes isolated.
$formulaSharedPath = Join-Path $projectRoot '.venv-formula\Lib\site-packages\semantic_shared.pth'
if (Test-Path -LiteralPath $formulaSharedPath) {
    Remove-Item -LiteralPath $formulaSharedPath -Force
}
Run-Python @('-m','pip','install','torch==2.11.0+cu128','torchvision==0.26.0+cu128','--index-url','https://download.pytorch.org/whl/cu128')
Run-Python @('-m','pip','install','-r',(Join-Path $projectRoot 'requirements-semantic.txt'),'pypandoc_binary==1.17')
Run-FormulaPython @('-m','pip','install','-r',(Join-Path $projectRoot 'requirements-semantic-formula.txt'))
if ($IncludeFormulaGPU) {
    # cu126 wheels bundle their CUDA libraries, so no system CUDA toolkit is
    # required; the local NVIDIA driver only needs to support CUDA 12.x.
    Run-GpuFormulaPython @('-m','pip','install','paddlepaddle-gpu==3.2.1','--index-url','https://www.paddlepaddle.org.cn/packages/stable/cu126/')
    Run-GpuFormulaPython @('-m','pip','install','-r',(Join-Path $projectRoot 'requirements-semantic-formula-gpu.txt'))
}
$pandocDir = Join-Path $projectRoot '.runtime\pandoc'
New-Item -ItemType Directory -Path $pandocDir -Force | Out-Null
# Do not ask pypandoc to print its executable path: PowerShell decodes that
# stdout through the active console code page, corrupting non-ASCII project
# paths. pypandoc_binary installs the executable at this stable package path.
$pandocBinary = Join-Path $projectRoot '.venv-gpu\Lib\site-packages\pypandoc\files\pandoc.exe'
if (!(Test-Path -LiteralPath $pandocBinary)) { throw "Pandoc executable not found at $pandocBinary" }
Copy-Item -LiteralPath $pandocBinary -Destination (Join-Path $pandocDir 'pandoc.exe') -Force
Run-Python @('-c','import torch; assert torch.cuda.is_available(); print(torch.cuda.get_device_name(0))')
Run-FormulaPython @('-c','import paddle, paddleocr, paddlex, tokenizers, ftfy; print(123)')
if ($IncludeFormulaGPU) {
    Run-GpuFormulaPython @('-c','import paddle; assert paddle.device.is_compiled_with_cuda() and paddle.device.cuda.device_count() > 0, "CUDA runtime unavailable"; print("formula-gpu-ok")')
}
if (!$SkipModels) {
    Run-Python @((Join-Path $projectRoot 'scripts\download_semantic_models.py'))
    $formulaRequest = Join-Path $projectRoot '.runtime\formula-download-request.json'
    New-Item -ItemType Directory -Path (Split-Path -Parent $formulaRequest) -Force | Out-Null
    Set-Content -LiteralPath $formulaRequest -Value '[]' -Encoding ascii
    Run-FormulaPython @((Join-Path $projectRoot 'scripts\formula_worker.py'), $formulaRequest)
    if ($IncludeFormulaGPU) {
        Run-GpuFormulaPython @((Join-Path $projectRoot 'scripts\formula_worker.py'), $formulaRequest)
    }
}
Write-Output 'Local semantic runtime ready. Run launch_semantic.ps1.'
