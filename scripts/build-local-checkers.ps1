param(
    [string]$DataDir = (Join-Path $env:USERPROFILE 'leaf-local')
)

$ErrorActionPreference = 'Stop'

try {
    $repo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).ProviderPath
    $projectDir = Join-Path $repo 'harness/archicad-compile'
    $project = Join-Path $projectDir 'Leaf.Archicad.ScriptHost.csproj'
    $fixture = Join-Path $projectDir 'fixtures/good'
    $dataRoot = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($DataDir)
    $publishDir = Join-Path $dataRoot 'bin/archicad-check-win'
    $checker = Join-Path $publishDir 'archicad-check.exe'
    $lockFiles = @(
        'harness/archicad-compile/packages.lock.json'
        'harness/archicad-compile/Sdk/packages.lock.json'
    )

    # Restoring from the index must not overwrite local, unstaged lockfile edits.
    & git -C $repo diff --quiet -- $lockFiles
    if ($LASTEXITCODE -ne 0) {
        throw 'Could not confirm that the Archicad checker lockfiles match the index.'
    }

    $buildDirs = foreach ($relativeDir in @('bin', 'obj', 'Sdk/bin', 'Sdk/obj')) {
        $directory = Join-Path $projectDir $relativeDir
        if ($checker.StartsWith("$directory\", [StringComparison]::OrdinalIgnoreCase)) {
            throw '-DataDir places the checker inside a temporary build directory.'
        }
        if (-not (Test-Path -LiteralPath $directory)) {
            $directory
        }
    }

    try {
        & dotnet publish $project -c Release -r win-x64 --self-contained true -o $publishDir
        if ($LASTEXITCODE -ne 0) {
            throw "Archicad checker publish failed with exit code $LASTEXITCODE."
        }

        $result = & $checker check $fixture
        if ($LASTEXITCODE -ne 0) {
            throw "Archicad checker fixture failed with exit code $LASTEXITCODE."
        }
        $report = ($result -join "`n") | ConvertFrom-Json
        if ('compiled' -cne $report.decision) {
            throw 'Archicad checker fixture did not report decision=compiled.'
        }
    } finally {
        & git -C $repo checkout -- $lockFiles
        $restoreExitCode = $LASTEXITCODE
        foreach ($directory in $buildDirs) {
            if (Test-Path -LiteralPath $directory) {
                $item = Get-Item -LiteralPath $directory -Force
                if (-not $item.FullName.StartsWith("$projectDir\", [StringComparison]::OrdinalIgnoreCase) -or
                    ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                    throw "Refusing to remove an unexpected build directory at $directory."
                }
                Remove-Item -LiteralPath $item.FullName -Recurse -Force
            }
        }
        if ($restoreExitCode -ne 0) {
            throw "Archicad checker lockfile restore failed with exit code $restoreExitCode."
        }
    }
    Write-Output $checker
} catch {
    Write-Error -ErrorRecord $_ -ErrorAction Continue
    exit 1
}
