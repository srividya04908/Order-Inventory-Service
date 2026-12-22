param(
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 8080,
    [string]$DbPath = "data/order_inventory.db"
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$env:PYTHONPATH = Join-Path $RepoRoot "src"

Set-Location $RepoRoot
python -m order_service --host $BindHost --port $Port --db-path $DbPath
