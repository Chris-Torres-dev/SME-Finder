param(
    [string]$ReleaseOutput = "",
    [string]$BuildPython = ""
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'release-output.ps1')
$repository = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).Path
if (-not $ReleaseOutput) {
    $ReleaseOutput = Join-Path (Split-Path -Parent $repository) 'sme-finder-release-output'
}
$ReleaseOutput = Resolve-SmeReleaseOutput -Path $ReleaseOutput
Assert-SmeFreshBuildOutput -Path $ReleaseOutput
if (-not $BuildPython) {
    $BuildPython = Join-Path $repository '.build-venv\Scripts\python.exe'
}
if (-not (Test-Path -LiteralPath $BuildPython -PathType Leaf)) {
    throw 'The isolated build interpreter does not exist.'
}
$BuildPython = (Resolve-Path -LiteralPath $BuildPython).Path
$pythonVersion = & $BuildPython -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"
if ($pythonVersion -ne '3.13') {
    throw "The build interpreter must be Python 3.13, not $pythonVersion."
}
$provenanceJson = & $BuildPython (Join-Path $PSScriptRoot 'release_metadata.py') provenance --repository $repository
if ($LASTEXITCODE -ne 0) { throw 'Release source provenance validation failed.' }
$provenance = $provenanceJson | ConvertFrom-Json
$version = $provenance.version

$workId = [guid]::NewGuid().ToString('N')
$workRoot = Join-Path $repository ".packaging-work\$workId"
$sourceRoot = Join-Path $workRoot 'src'
$denylist = Join-Path $workRoot 'private-denylist.txt'
$pyinstallerWork = Join-Path $workRoot 'pyinstaller'
New-Item -ItemType Directory -Path $workRoot -ErrorAction Stop | Out-Null
New-Item -ItemType Directory -Path $ReleaseOutput -ErrorAction Stop | Out-Null

& $BuildPython (Join-Path $PSScriptRoot 'prepare_build_source.py') --repository $repository --output $sourceRoot --denylist $denylist
if ($LASTEXITCODE -ne 0) { throw 'Private build-source preparation failed.' }

$originalPythonPath = $env:PYTHONPATH
$originalBuildSource = $env:SME_FINDER_BUILD_SOURCE
$originalRepository = $env:SME_FINDER_REPOSITORY
# Keep the unsanitized caller's checkout out of Python's import search path.
Push-Location -LiteralPath $sourceRoot
try {
    $env:PYTHONPATH = $null
    $env:SME_FINDER_BUILD_SOURCE = $sourceRoot
    $env:SME_FINDER_REPOSITORY = $repository
    & $BuildPython -m PyInstaller --noconfirm --clean --distpath (Join-Path $ReleaseOutput 'application') --workpath $pyinstallerWork (Join-Path $PSScriptRoot 'SME-Finder.spec')
    if ($LASTEXITCODE -ne 0) { throw 'PyInstaller build failed.' }
} finally {
    Pop-Location
    $env:PYTHONPATH = $originalPythonPath
    $env:SME_FINDER_BUILD_SOURCE = $originalBuildSource
    $env:SME_FINDER_REPOSITORY = $originalRepository
}

$executable = Join-Path $ReleaseOutput 'application\SME Finder\SME Finder.exe'
if (-not (Test-Path -LiteralPath $executable -PathType Leaf)) {
    throw 'Expected one-folder executable was not produced.'
}
$verifiedProvenanceJson = & $BuildPython (Join-Path $PSScriptRoot 'release_metadata.py') provenance --repository $repository
if ($LASTEXITCODE -ne 0) { throw 'Post-build source provenance validation failed.' }
$verifiedProvenance = $verifiedProvenanceJson | ConvertFrom-Json
if ($verifiedProvenance.build_sha -ne $provenance.build_sha -or $verifiedProvenance.version -ne $version) {
    throw 'Release source changed while the frozen application was being built.'
}
$metadata = [ordered]@{
    version = $version
    build_sha = $provenance.build_sha
    source_clean = [bool]$provenance.source_clean
    python = (& $BuildPython --version 2>&1).ToString()
    pyinstaller = (& $BuildPython -m PyInstaller --version).ToString()
    architecture = 'x64'
    executable = 'application/SME Finder/SME Finder.exe'
    work_id = $workId
}
$metadata | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $ReleaseOutput 'PRIVATE-BUILD-METADATA.json') -Encoding utf8
Write-Output ('BUILD_WORK_ROOT=' + $workRoot)
Write-Output ('PRIVATE_DENYLIST=' + $denylist)
Write-Output ('EXECUTABLE=' + $executable)
