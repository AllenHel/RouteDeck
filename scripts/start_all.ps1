# RouteDeck · 通用幂等启动脚本（基于 config.local.json 或 config.example.json 自动探测路径与通道）
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$logsDir = Join-Path $root 'logs'
New-Item -ItemType Directory -Path $logsDir -Force | Out-Null

$localCfgPath = Join-Path $root 'config.local.json'
if (Test-Path $localCfgPath) {
  try {
    $cfg = Get-Content $localCfgPath -Raw -Encoding UTF8 | ConvertFrom-Json
  } catch {
    Write-Error "本地配置文件 config.local.json 格式非法，请检查 JSON 括号与逗号：$($_.Exception.Message)"
    exit 1
  }
} else {
  $exampleCfgPath = Join-Path $root 'config.example.json'
  if (-not (Test-Path $exampleCfgPath)) {
    Write-Error "未找到 config.local.json 或 config.example.json。"
    exit 1
  }
  $cfg = Get-Content $exampleCfgPath -Raw -Encoding UTF8 | ConvertFrom-Json
}

# 自动探测 Pythonw（优先使用项目内置 .venv）
$pywCandidates = @(
  (Join-Path $root '.venv\Scripts\pythonw.exe'),
  (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source,
  "$env:LOCALAPPDATA\Programs\Python\Python313\pythonw.exe",
  "$env:LOCALAPPDATA\Programs\Python\Python312\pythonw.exe",
  "$env:LOCALAPPDATA\Programs\Python\Python311\pythonw.exe",
  (Join-Path $root '.venv\Scripts\python.exe'),
  (Get-Command python.exe -ErrorAction SilentlyContinue).Source
)
$pyw = $pywCandidates | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
if (-not $pyw) {
  Write-Error "未找到 Python 运行时，请先安装 Python 3.11+ 或运行 scripts\install_win.ps1。"
  exit 1
}

# 自动探测 Mihomo 内核
$mihomoConfigured = if ($cfg.paths -and $cfg.paths.mihomo_exe) { [Environment]::ExpandEnvironmentVariables($cfg.paths.mihomo_exe) } else { "" }
$mihomoCandidates = @(
  $mihomoConfigured,
  "C:\Program Files\Clash Verge\verge-mihomo.exe",
  "C:\Program Files\Clash Verge\clash-verge-mihomo.exe",
  "$env:LOCALAPPDATA\Programs\Clash Verge\verge-mihomo.exe",
  "C:\Program Files\Clash Party\resources\sidecar\mihomo.exe",
  "$env:LOCALAPPDATA\Programs\Clash Party\resources\sidecar\mihomo.exe",
  "C:\Program Files\Mihomo Party\resources\sidecar\mihomo.exe",
  "$env:LOCALAPPDATA\Programs\Mihomo Party\resources\sidecar\mihomo.exe",
  "$env:LOCALAPPDATA\Programs\mihomo\mihomo.exe"
)
$mihomo = $mihomoCandidates | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1

function Test-PortListening($port) {
  (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) -ne $null
}

function Test-PanelHealth($port) {
  try {
    $res = Invoke-RestMethod -Uri ("http://127.0.0.1:{0}/api/health" -f $port) -TimeoutSec 2 -ErrorAction Stop
    return ($res.ok -eq $true -and ($res.service -eq 'RouteDeck' -or $res.service -eq 'ary-ProxyMax'))
  } catch {
    return $false
  }
}

function Start-HiddenDetached {
  param(
    [Parameter(Mandatory = $true)][string]$FilePath,
    [string[]]$ArgumentList = @(),
    [Parameter(Mandatory = $true)][string]$WorkingDirectory,
    [string]$LogPath = ""
  )
  $payloadJson = (@{
    cmd = @($FilePath) + $ArgumentList
    cwd = $WorkingDirectory
    log = $LogPath
  } | ConvertTo-Json -Compress)
  $b64 = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($payloadJson))
  $pyCode = "import base64,json,subprocess;p=json.loads(base64.b64decode('$b64'));lp=p.get('log') or '';out=open(lp,'a',encoding='utf-8',errors='replace') if lp else subprocess.DEVNULL;subprocess.Popen(p['cmd'],cwd=p['cwd'],stdin=subprocess.DEVNULL,stdout=out,stderr=out,creationflags=0x08000200);(out.close() if lp else None)"
  $cmdLine = '"' + $pyw + '" -c "' + $pyCode + '"'
  Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
    CommandLine = $cmdLine
    CurrentDirectory = $WorkingDirectory
  } | Out-Null
}

# 1. 按配置拉起受控代理内核（仅当对应配置文件真实存在时，并补齐保活与恢复上次节点）
$statePath = Join-Path $root 'state.json'
$savedChannels = $null
if (Test-Path $statePath) {
  try {
    $stateObj = Get-Content $statePath -Raw -Encoding UTF8 | ConvertFrom-Json
    $savedChannels = $stateObj.channels
  } catch {}
}
if ($mihomo) {
  foreach ($ch in $cfg.channels) {
    if (-not $ch.managed) { continue }
    $port = [int]$ch.port
    $ctrlPort = if ($ch.ctrl_port) { [int]$ch.ctrl_port } else { 0 }
    $groupName = if ($ch.group) { [string]$ch.group } else { "" }
    $relCfg = if ($ch.config_path) { [Environment]::ExpandEnvironmentVariables($ch.config_path) } else { "runtime/$($ch.id)/config.yaml" }
    $yamlPath = if ([System.IO.Path]::IsPathRooted($relCfg)) { $relCfg } else { Join-Path $root $relCfg }
    $rtDir = Split-Path -Parent $yamlPath
    if ((Test-Path $yamlPath) -and (-not (Test-PortListening $port))) {
      try {
        $stabB64 = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($yamlPath))
        & $pyw -c "import base64,sys;from pathlib import Path;sys.path.insert(0,sys.argv[1]);from src.clash_client import ensure_mihomo_config_file_stability;ensure_mihomo_config_file_stability(Path(base64.b64decode(sys.argv[2]).decode('utf-8')))" $root $stabB64 | Out-Null
      } catch {}
      New-Item -ItemType Directory -Path $rtDir -Force | Out-Null
      $logPath = Join-Path $rtDir 'run.log'
      Start-HiddenDetached -FilePath $mihomo -ArgumentList @('-d', $rtDir, '-f', $yamlPath) -WorkingDirectory $rtDir -LogPath $logPath
      for ($i = 0; $i -lt 15; $i++) {
        if ((Test-PortListening $port) -and ($ctrlPort -le 0 -or (Test-PortListening $ctrlPort))) { break }
        Start-Sleep -Milliseconds 200
      }
      if ($ctrlPort -gt 0 -and $groupName -and $savedChannels -and (Test-PortListening $ctrlPort)) {
        $chState = $savedChannels.PSObject.Properties[$ch.id]
        if ($chState -and $chState.Value) {
          $isKilled = [bool]$chState.Value.killed
          $lastNode = [string]$chState.Value.last_node
          if ((-not $isKilled) -and $lastNode) {
            try {
              $restorePayload = (@{
                ctrl_port = $ctrlPort
                group = $groupName
                node = $lastNode
              } | ConvertTo-Json -Compress)
              $restoreB64 = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($restorePayload))
              & $pyw -c "import base64,json,sys,urllib.parse,urllib.request;p=json.loads(base64.b64decode(sys.argv[1]).decode('utf-8'));o=urllib.request.build_opener(urllib.request.ProxyHandler({}));u='http://127.0.0.1:'+str(p['ctrl_port'])+'/proxies/'+urllib.parse.quote(p['group']);b=json.dumps({'name':p['node']},ensure_ascii=False).encode('utf-8');r=urllib.request.Request(u,data=b,method='PUT',headers={'Content-Type':'application/json'});o.open(r,timeout=5).read()" $restoreB64 | Out-Null
            } catch {}
          }
        }
      }
    }
  }
}

# 2. 拉起总控面板服务（记录启动日志并核验健康接口）
$panelPort = if ($cfg.panel -and $cfg.panel.port) { [int]$cfg.panel.port } else { 7788 }
$serverLog = Join-Path $logsDir 'server_startup.log'
if (Test-PortListening $panelPort) {
  if (-not (Test-PanelHealth $panelPort)) {
    Write-Error "端口 $panelPort 已被其他程序占用（非 RouteDeck 服务），请在 config.local.json 修改 panel.port 或释放该端口。"
    exit 1
  }
} else {
  Start-HiddenDetached -FilePath $pyw -ArgumentList @('-m', 'src.server') -WorkingDirectory $root -LogPath $serverLog
  $healthy = $false
  for ($i = 0; $i -lt 25; $i++) {
    if (Test-PanelHealth $panelPort) {
      $healthy = $true
      break
    }
    Start-Sleep -Milliseconds 200
  }
  if (-not $healthy) {
    Write-Error "总控后台启动未就绪，请检查日志：$serverLog（常见原因：缺少 PyYAML/Pillow 依赖，请运行 scripts\install_win.ps1）。"
    exit 1
  }
}

# 3. 拉起屏幕右侧悬浮状态条
$dockRunning = Get-CimInstance Win32_Process -Filter "Name LIKE 'python%'" -ErrorAction SilentlyContinue |
  Where-Object { $_.CommandLine -match 'src\.floating_dock' }
if (-not $dockRunning) {
  $dockLog = Join-Path $logsDir 'dock_startup.log'
  Start-HiddenDetached -FilePath $pyw -ArgumentList @('-m', 'src.floating_dock') -WorkingDirectory $root -LogPath $dockLog
}
