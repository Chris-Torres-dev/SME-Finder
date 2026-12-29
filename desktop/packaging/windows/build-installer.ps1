param(
    [Parameter(Mandatory = $true)][string]$IsccPath,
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
if (-not $BuildPython) {
    $BuildPython = Join-Path $repository '.build-venv\Scripts\python.exe'
}
if (-not (Test-Path -LiteralPath $BuildPython -PathType Leaf)) { throw 'The isolated build interpreter is unavailable.' }
$provenanceJson = & $BuildPython (Join-Path $PSScriptRoot 'release_metadata.py') provenance --repository $repository
if ($LASTEXITCODE -ne 0) { throw 'Release source provenance validation failed.' }
$provenance = $provenanceJson | ConvertFrom-Json
$version = $provenance.version
Assert-SmeFreshInstallerOutput -Path $ReleaseOutput -Version $version
$metadataPath = Join-Path $ReleaseOutput 'PRIVATE-BUILD-METADATA.json'
if (-not (Test-Path -LiteralPath $metadataPath -PathType Leaf)) { throw 'Private build metadata is unavailable.' }
$metadata = Get-Content -Raw -LiteralPath $metadataPath | ConvertFrom-Json
if ($metadata.version -ne $version -or $metadata.build_sha -ne $provenance.build_sha -or -not $metadata.source_clean) {
    throw 'Frozen application provenance does not match the clean installer source.'
}
$sourceDir = Join-Path $ReleaseOutput 'application\SME Finder'
$installerDir = Join-Path $ReleaseOutput 'installer'
if (-not (Test-Path -LiteralPath $IsccPath -PathType Leaf)) { throw 'ISCC.exe is unavailable.' }
if (-not (Test-Path -LiteralPath (Join-Path $sourceDir 'SME Finder.exe') -PathType Leaf)) { throw 'Frozen app is unavailable.' }
if ($metadata.work_id -notmatch '^[a-fA-F0-9]{32}$') { throw 'Build work ID is invalid.' }
$denylist = Join-Path $repository ".packaging-work\$($metadata.work_id)\private-denylist.txt"
if (-not (Test-Path -LiteralPath $denylist -PathType Leaf)) { throw 'The build privacy checks require the original private denylist.' }
$scanner = Join-Path $PSScriptRoot 'artifact_scan.py'
& $BuildPython $scanner $sourceDir --denylist $denylist
if ($LASTEXITCODE -ne 0) { throw 'Frozen application privacy scan failed.' }
New-Item -ItemType Directory -Path $installerDir -Force -ErrorAction Stop | Out-Null

& $IsccPath "/DMyAppVersion=$version" "/DMySourceDir=$sourceDir" "/DMyOutputDir=$installerDir" (Join-Path $PSScriptRoot 'SME-Finder.iss') | Tee-Object -Variable compilerOutput
if ($LASTEXITCODE -ne 0) { throw 'Inno Setup compilation failed.' }
$engineVersionLines = @($compilerOutput | ForEach-Object { $_.ToString() } | Where-Object { $_ -match '^Compiler engine version: Inno Setup ([0-9]+(?:\.[0-9]+){2})$' })
if ($engineVersionLines.Count -ne 1) { throw 'Inno Setup compiler version could not be derived from compiler output.' }
$innoVersion = [regex]::Match($engineVersionLines[0], '([0-9]+(?:\.[0-9]+){2})$').Groups[1].Value
$installer = Join-Path $installerDir "SME-Finder-Setup-$version.exe"
if (-not (Test-Path -LiteralPath $installer -PathType Leaf)) { throw 'Expected installer was not created.' }
& $BuildPython $scanner $installer --denylist $denylist
if ($LASTEXITCODE -ne 0) { throw 'Installer privacy scan failed.' }
$hash = (Get-FileHash -LiteralPath $installer -Algorithm SHA256).Hash.ToLowerInvariant()
("$hash  " + (Split-Path -Leaf $installer)) | Set-Content -LiteralPath (Join-Path $ReleaseOutput 'SHA256SUMS.txt') -Encoding ascii
$metadata | Add-Member -NotePropertyName inno_setup -NotePropertyValue $innoVersion -Force
$metadata | Add-Member -NotePropertyName installer -NotePropertyValue (Split-Path -Leaf $installer) -Force
$metadata | Add-Member -NotePropertyName installer_size -NotePropertyValue (Get-Item -LiteralPath $installer).Length -Force
$metadata | Add-Member -NotePropertyName installer_sha256 -NotePropertyValue $hash -Force
$metadata | ConvertTo-Json | Set-Content -LiteralPath $metadataPath -Encoding utf8
& $BuildPython (Join-Path $PSScriptRoot 'release_metadata.py') manifest `
    --metadata $metadataPath `
    --installer $installer `
    --output (Join-Path $ReleaseOutput 'RELEASE-MANIFEST.txt') `
    --qa-summary 'Build completed; final installer verification pending.'
if ($LASTEXITCODE -ne 0) { throw 'Release manifest generation failed.' }
Write-Output ('INSTALLER=' + $installer)
Write-Output ('SHA256=' + $hash)
