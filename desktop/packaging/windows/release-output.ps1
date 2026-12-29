# Release outputs must be isolated so a new build cannot overwrite an older release.
function Resolve-SmeReleaseOutput {
    param([Parameter(Mandatory = $true)][string]$Path)
    if ($Path -notmatch '^(?:[A-Za-z]:[\\/]|\\\\[^\\/]+[\\/][^\\/]+[\\/])') {
        throw 'Release output must be an absolute path.'
    }
    $resolved = [System.IO.Path]::GetFullPath($Path).TrimEnd([System.IO.Path]::DirectorySeparatorChar, [System.IO.Path]::AltDirectorySeparatorChar)
    if ((Split-Path -Leaf $resolved) -ne 'sme-finder-release-output') {
        throw 'Release output directory must be named sme-finder-release-output.'
    }
    return $resolved
}

function Assert-SmeFreshBuildOutput {
    param([Parameter(Mandatory = $true)][string]$Path)
    if (Test-Path -LiteralPath $Path) {
        throw 'Release output already exists. Choose a fresh isolated output directory.'
    }
    if (-not (Test-Path -LiteralPath (Split-Path -Parent $Path) -PathType Container)) {
        throw 'The release output parent directory does not exist.'
    }
}

function Assert-SmeFreshInstallerOutput {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$Version
    )
    if (-not (Test-Path -LiteralPath $Path -PathType Container)) {
        throw 'The release output directory does not exist.'
    }
    $targets = @(
        (Join-Path $Path "installer\SME-Finder-Setup-$Version.exe"),
        (Join-Path $Path 'SHA256SUMS.txt'),
        (Join-Path $Path 'RELEASE-MANIFEST.txt')
    )
    foreach ($target in $targets) {
        if (Test-Path -LiteralPath $target) {
            throw 'An installer release artifact already exists. Use a fresh isolated build output.'
        }
    }
}
