<#
.SYNOPSIS
  Start the local UC4 Commercial Cockpit API against the isolated `uc4_provenance_demo` database.
  Never modifies `.env` or the primary `uc4` database.
#>
$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent $PSScriptRoot
$py = Join-Path $repoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
  throw "Virtual environment python not found at $py"
}

$code = @"
import os, sys
from urllib.parse import urlparse, urlunparse
sys.path.insert(0, r'$repoRoot')
from infra.settings import get_settings
base = urlparse(get_settings().database_url)
demo_url = urlunparse(base._replace(path='/uc4_provenance_demo'))
os.environ['DATABASE_URL'] = demo_url
os.environ['TEST_DATABASE_URL'] = demo_url
os.environ['AUTH_MODE'] = 'demo'
get_settings.cache_clear()
import uvicorn
from api.main import create_app
app = create_app(demo_url, auth_mode='demo')
uvicorn.run(app, host='127.0.0.1', port=8000, log_level='info')
"@

Write-Host "Starting FastAPI against uc4_provenance_demo (AUTH_MODE=demo) on http://127.0.0.1:8000 ..."
& $py -c $code
