# Build app/static/css/app.css with the Tailwind standalone CLI (Windows).
# Usage: powershell -ExecutionPolicy Bypass -File scripts/build_css.ps1 [-Watch]
# Downloads the pinned CLI into tools\ (gitignored) when it is missing.
param(
    [switch]$Watch
)

$ErrorActionPreference = "Stop"
$Version = "v3.4.17"
$Root = Split-Path -Parent $PSScriptRoot
$Tools = Join-Path $Root "tools"
$Cli = Join-Path $Tools "tailwindcss.exe"

if (-not (Test-Path $Cli)) {
    New-Item -ItemType Directory -Force -Path $Tools | Out-Null
    $Arch = if ($env:PROCESSOR_ARCHITECTURE -eq "ARM64") { "arm64" } else { "x64" }
    $Url = "https://github.com/tailwindlabs/tailwindcss/releases/download/$Version/tailwindcss-windows-$Arch.exe"
    Write-Host "Downloading Tailwind CLI $Version from $Url"
    Invoke-WebRequest -Uri $Url -OutFile "$Cli.part" -UseBasicParsing
    Move-Item -Force "$Cli.part" $Cli
}

$CliArgs = @(
    "-c", (Join-Path $Root "tailwind\tailwind.config.js"),
    "-i", (Join-Path $Root "tailwind\input.css"),
    "-o", (Join-Path $Root "app\static\css\app.css"),
    "--minify"
)
if ($Watch) { $CliArgs += "--watch" }

Push-Location $Root
try {
    & $Cli @CliArgs
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}
