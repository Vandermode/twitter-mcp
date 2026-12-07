$projectCli = Join-Path $PSScriptRoot '.venv/Scripts/xintel.exe'
$installedCli = Join-Path $env:LOCALAPPDATA 'XIntelligenceService/venv/Scripts/xintel.exe'
if (Test-Path -LiteralPath $projectCli) {
    & $projectCli @args
} elseif (Test-Path -LiteralPath $installedCli) {
    & $installedCli @args
} else {
    & uv run --frozen --project $PSScriptRoot xintel @args
}
exit $LASTEXITCODE
