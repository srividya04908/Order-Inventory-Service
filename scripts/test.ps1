$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$env:PYTHONPATH = Join-Path $RepoRoot "src"

Set-Location $RepoRoot
python -m unittest discover -s tests -p "test_*.py" -v
