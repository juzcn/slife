# Build the slife image through mainland-China package mirrors.
#
# The Dockerfile's defaults are the public indexes.  This script passes the
# four build args for a network that reaches the domestic mirrors better; any
# extra arguments go to `docker build` (for example --no-cache).
$ErrorActionPreference = "Stop"

Set-Location (Split-Path -Parent $PSScriptRoot)
$image = if ($env:SLIFE_IMAGE) { $env:SLIFE_IMAGE } else { "slife:local" }

$command = @(
    "build",
    "--build-arg", "UV_DEFAULT_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple",
    "--build-arg", "PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple",
    "--build-arg", "NPM_CONFIG_REGISTRY=https://registry.npmmirror.com",
    "--build-arg", "NODE_MIRROR=https://npmmirror.com/mirrors/node",
    "-f", "docker/Dockerfile",
    "-t", $image
) + $args + @(".")

& docker @command
exit $LASTEXITCODE
