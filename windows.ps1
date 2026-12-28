# Windows PowerShell 5.1 or PowerShell 7
param([ValidateSet('start','stop')][string]$Action = 'start', [switch]$AppOnly)
$ErrorActionPreference = 'Stop'
$data = Join-Path $env:LOCALAPPDATA 'AssetHub'
$state = "$data\assethub-ingest\ai"
$logs = "$data\logs"
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'

function Get-AssetProcess($name) {
    $file = "$logs\$name.pid"
    if (Test-Path $file) {
        $record = Get-Content $file -Raw | ConvertFrom-Json
        $process = Get-Process -Id $record.id -ErrorAction SilentlyContinue
        if ($process -and $process.StartTime.Ticks -eq $record.ticks) { return $process }
    }
}

function Start-AssetProcess($name, $directory, $exe, $arguments) {
    if (Get-AssetProcess $name) { return }
    $process = Start-Process -WindowStyle Hidden -WorkingDirectory $directory -FilePath $exe -ArgumentList $arguments -PassThru -RedirectStandardError "$logs\$name.err.log" -RedirectStandardOutput "$logs\$name.out.log"
    @{id=$process.Id; ticks=$process.StartTime.Ticks} | ConvertTo-Json | Set-Content "$logs\$name.pid"
}

function Wait-AssetEndpoint($url) {
    for ($i=0; $i -lt 35; $i++) {
        try { return Invoke-RestMethod $url -TimeoutSec 2 -UseBasicParsing }
        catch { Start-Sleep -Milliseconds 800 }
    }
    throw "Unavailable $url. See $logs"
}

$queues = 'control','analysis','index','importer'
if ($Action -eq 'stop') {
    $targets = @('beat','web','api','gateway') + $queues
    if (!$AppOnly) { $targets += @('qdrant','redis') }
    foreach ($name in $targets) {
        $process = Get-AssetProcess $name
        if ($process) {
            taskkill.exe /PID $process.Id /T /F | Out-Null
            if ($LASTEXITCODE) { throw "Failed to stop $name" }
            $process.WaitForExit()
        }
    }
    if ($AppOnly) { return }
    $mysqlProcess = Get-AssetProcess mysql
    if ($mysqlProcess -and (Test-Path "$data\mysql\admin.ini")) {
        & mysqladmin.exe "--defaults-file=$data\mysql\admin.ini" shutdown
        if ($LASTEXITCODE) { throw 'Local AssetHub MySQL shutdown failed' }
        if (!$mysqlProcess.WaitForExit(30000)) { throw 'Local AssetHub MySQL still stopping' }
    }
    return
}

if (!(Test-Path "$data\assethub-native.json")) { throw "Missing $data\assethub-native.json" }
$installers = Join-Path $PSScriptRoot 'cli\windows'
$skills = Join-Path $PSScriptRoot 'skills'
foreach ($package in 'CLI','Codex','WorkBuddy') {
    if (!(Test-Path "$installers\AssetHub-$package-Setup.exe" -PathType Leaf)) {
        Push-Location $installers
        try {
            & "$installers\build.ps1" -SkillFile "$skills\assethub\SKILL.md" -WorkBuddyFile "$skills\workbuddy\assethub\SKILL.md" -CommonFile "$skills\COMMON.md"
        } finally { Pop-Location }
        break
    }
}
foreach ($folder in $logs,"$state\inbox","$data\assethub-native\media","$data\broker","$data\vector") {
    New-Item -ItemType Directory -Force $folder | Out-Null
}
foreach ($file in @("$state\redis-password")) {
    if (!(Test-Path $file)) {
        $bytes = New-Object byte[] 32
        $generator = [Security.Cryptography.RandomNumberGenerator]::Create()
        try { $generator.GetBytes($bytes) } finally { $generator.Dispose() }
        [BitConverter]::ToString($bytes).Replace('-','') | Set-Content $file -NoNewline -Encoding ascii
    }
}
function Find-AssetTool($folder, $name) {
    $tool = Get-ChildItem "$data\$folder" -Recurse -Filter $name -File -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($tool) { return $tool.FullName }
    return (Get-Command $name -CommandType Application -ErrorAction Stop).Source
}
$redis = Find-AssetTool redis redis-server.exe
$qdrant = Find-AssetTool qdrant qdrant.exe
$magick = Split-Path (Find-AssetTool magick magick.exe)
$exif = Split-Path (Find-AssetTool exiftool exiftool.exe)
$env:PATH = "$magick;$exif;$data\ffmpeg;$env:PATH"
$env:PYTHONUTF8 = '1'
Get-Command ffmpeg.exe,ffprobe.exe | Out-Null
if (!(Get-AssetProcess web) -and !(Get-AssetProcess api) -and !(Get-AssetProcess gateway)) {
    uv sync --project $PSScriptRoot --frozen --python 3.12
    if ($LASTEXITCODE) { throw 'Shared Python environment sync failed' }
}
if (!(Test-Path $python)) { throw "Missing shared interpreter $python" }
if ((Test-Path "$data\mysql\my.ini") -and (Test-Path "$data\mysql\admin.ini")) {
    Start-AssetProcess mysql "$data\mysql" (Get-Command mysqld.exe).Source "--defaults-file=`"$data\mysql\my.ini`""
    & mysqladmin.exe "--defaults-file=$data\mysql\admin.ini" --wait=15 --silent ping
    if ($LASTEXITCODE) { throw 'Local AssetHub MySQL startup failed' }
}
# Read only AssetHub defaults. Never execute .env or override inherited settings.
$envFile = Join-Path $PSScriptRoot '.env'
if (Test-Path -LiteralPath $envFile -PathType Leaf) {
    foreach ($line in (Get-Content -LiteralPath $envFile -Encoding UTF8)) {
        if ($line -cmatch '^\s*(BAILIAN_REGION|BAILIAN_WORKSPACE|STUDIOLAB_VISION|STUDIOLAB_SEND_PREVIEWS|AH_DAY_CNY|AH_MONTH_CNY|AH_AFTER_REF|AH_SCENE_DETECT|AH_VIDEO_FRAME_SIDE|AH_VECTOR_DIM|AH_QUERY_INSTRUCTION|AH_HEIC_CACHE_MIB|AH_REDIS_PORT|DASHSCOPE_API_KEY|ASSETHUB_SHARE_ROOT)\s*=\s*(.+?)\s*$') {
            $key = $Matches[1]
            $value = $Matches[2].Trim('"', "'")
            if ($value -and $null -eq [Environment]::GetEnvironmentVariable($key)) {
                [Environment]::SetEnvironmentVariable($key, $value, 'Process')
            }
        }
    }
}
if ($env:AH_VIDEO_FRAME_SIDE -and $env:AH_VIDEO_FRAME_SIDE -notin @('768','1024')) { throw 'Invalid AH_VIDEO_FRAME_SIDE' }
if ($env:AH_QUERY_INSTRUCTION -and $env:AH_QUERY_INSTRUCTION -notin @('0','1')) { throw 'Invalid AH_QUERY_INSTRUCTION' }
if ($env:AH_HEIC_CACHE_MIB -and $env:AH_HEIC_CACHE_MIB -notmatch '^[1-9][0-9]*$') { throw 'Invalid AH_HEIC_CACHE_MIB' }
$redisPort = if ($env:AH_REDIS_PORT) { [int]$env:AH_REDIS_PORT } else { 16379 }
if ($redisPort -lt 1 -or $redisPort -gt 65535) { throw 'Invalid AH_REDIS_PORT' }
if (!(Get-AssetProcess redis)) {
    $password = Get-Content "$state\redis-password"
    "bind 127.0.0.1","port $redisPort","appendonly yes","requirepass $password" | Set-Content "$data\broker\redis.conf" -Encoding ascii
    Start-AssetProcess redis "$data\broker" $redis 'redis.conf'
}
$env:QDRANT__SERVICE__HOST = '127.0.0.1'
$env:QDRANT__TELEMETRY_DISABLED = 'true'
Start-AssetProcess qdrant "$data\vector" $qdrant '--disable-telemetry'
$collections = Wait-AssetEndpoint 'http://127.0.0.1:6333/collections'
if ($env:AH_VECTOR_DIM -and $env:AH_VECTOR_DIM -notin @('1024','2560')) { throw 'Invalid AH_VECTOR_DIM' }
if ($env:AH_VECTOR_DIM -eq '2560') {
    $target = Invoke-RestMethod 'http://127.0.0.1:6333/collections/assethub_native_2560' -UseBasicParsing
    if ($target.result.config.params.vectors.visual.size -ne 2560) { throw 'Verify 2560 collection before switching' }
} elseif ('assethub_native_v1' -notin $collections.result.collections.name) {
    Invoke-RestMethod 'http://127.0.0.1:6333/collections/assethub_native_v1' -UseBasicParsing -Method Put -ContentType application/json -Body '{"vectors":{"visual":{"size":1024,"distance":"Cosine"}}}' | Out-Null
}
& $python -m assethub_backend.maintenance.migrate_search
if ($LASTEXITCODE) { throw 'Search schema migration failed' }
& $python -c "from assethub_backend.queue import job_service, batches, celery_tasks; from assethub_backend.catalog import search_index; from assethub_backend.ingest import ingress; job_service.init(recover=False); batches.init(); search_index.backfill(); celery_tasks.broker().ping(); ingress.recover()"
if ($LASTEXITCODE) { throw 'Database or broker initialization failed' }
foreach ($queue in $queues) {
    $pool = if ($queue -eq 'control') { '--pool=solo --concurrency=1' }
            elseif ($queue -eq 'importer') { '--pool=threads --concurrency=9' }
            else { '--pool=threads --concurrency=8' }
    Start-AssetProcess $queue $PSScriptRoot $python "-m celery -A assethub_backend.queue.celery_tasks:app worker -n $queue@%h -Q $queue $pool --without-mingle --without-gossip --loglevel=WARNING"
}
Start-AssetProcess beat $PSScriptRoot $python "-m celery -A assethub_backend.queue.celery_tasks:app beat --schedule ""$state\beat.db"" --loglevel=WARNING"
Start-AssetProcess web $PSScriptRoot $python '-m uvicorn assethub_backend.http.app:api --host 127.0.0.1 --port 8282 --no-proxy-headers --no-access-log'
Start-AssetProcess api $PSScriptRoot $python '-m uvicorn assethub_backend.http.app:api --host 127.0.0.1 --port 8788 --no-proxy-headers --no-access-log'
Wait-AssetEndpoint 'http://127.0.0.1:8282/health'
Wait-AssetEndpoint 'http://127.0.0.1:8788/health'
Write-Output 'http://127.0.0.1:8282/library'
