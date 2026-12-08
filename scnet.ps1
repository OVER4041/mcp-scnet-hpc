param(
    [string]$Command,
    [string]$Cluster = 'scnet',
    [string]$Workdir = '.',
    [string]$Environment
)
$directArgs = @('-m', 'scnet_mcp.direct', '--config', (Join-Path $PSScriptRoot 'config.toml'), '--cluster', $Cluster, '--workdir', $Workdir)
if ($Environment) { $directArgs += @('--environment', $Environment) }
if ($PSBoundParameters.ContainsKey('Command')) { $directArgs += @('-c', $Command) }
& (Join-Path $PSScriptRoot '.venv/Scripts/python.exe') @directArgs
exit $LASTEXITCODE
