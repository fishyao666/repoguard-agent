$ErrorActionPreference = 'Stop'
$taskRoot = 'D:\AgentProject\CityFlow'
$env:TEMP = Join-Path $taskRoot 'tmp'
$env:TMP = $env:TEMP
$env:PIP_CACHE_DIR = Join-Path $taskRoot '.cache\pip'
$env:PYRIGHT_PYTHON_CACHE_DIR = Join-Path $taskRoot '.cache\pyright'
$env:PYRIGHT_PYTHON_ENV_DIR = Join-Path $taskRoot '.cache\pyright\nodeenv'
$env:TREE_SITTER_LANGUAGE_PACK_CACHE_DIR = Join-Path $taskRoot '.cache\tree-sitter'
$env:REPOGUARD_PORT = '8765'
$env:PATH = 'D:\DockerDesktop\resources\bin;' + $env:PATH
Set-Location -LiteralPath $taskRoot
& (Join-Path $taskRoot '.venv\Scripts\python.exe') (Join-Path $taskRoot 'server.py')
