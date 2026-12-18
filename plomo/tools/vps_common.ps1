# Shared by the publishing scripts: locates Python and runs vps_sync.py over SSH (no boto3/venv needed).
# Usage: . "$PSScriptRoot\vps_common.ps1" ; Invoke-VpsSync sync "<folder>" "<prefix>"
function Get-VpsPython {
    $root = Split-Path $PSScriptRoot -Parent
    $bundled = Join-Path $root '.tools\vcpkg\downloads\tools\python\python-3.14.7-x64\python.exe'
    if (Test-Path $bundled) { return $bundled }
    $system = (Get-Command python -ErrorAction SilentlyContinue).Source
    if ($system) { return $system }
    $pyLauncher = (Get-Command py -ErrorAction SilentlyContinue).Source
    if ($pyLauncher) { return $pyLauncher }
    throw "No encuentro Python en el PATH. Instala Python 3 (python.org) y vuelve a intentarlo."
}

function Invoke-VpsSync {
    $py = Get-VpsPython
    & $py (Join-Path $PSScriptRoot 'vps_sync.py') @args
    if ($LASTEXITCODE) { throw "vps_sync.py fallo (codigo $LASTEXITCODE); mira el mensaje de arriba." }
}
