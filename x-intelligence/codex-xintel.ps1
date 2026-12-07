$cli = Join-Path $env:LOCALAPPDATA 'XIntelligenceService/venv/Scripts/xintel.exe'
if (-not (Test-Path -LiteralPath $cli)) {
    throw 'Install the Windows runtime described in README.md first.'
}
# Forward slashes make the path a portable TOML literal on Windows.
$pathValue = $cli.Replace('\', '/')
$commandOption = 'mcp_servers.xintel.command="' + $pathValue.Replace('"','\"') + '"'
& codex -c $commandOption -c 'mcp_servers.xintel.args=["mcp"]' @args
exit $LASTEXITCODE
