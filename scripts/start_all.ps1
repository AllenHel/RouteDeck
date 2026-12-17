# ary-ProxyMax · 通用幂等启动脚本（基于 config.local.json 或 config.example.json 自动探测路径与通道）
$ErrorActionPreference = 'SilentlyContinue'
$root = Split-Path -Parent $PSScriptRoot

$cfgPath = Join-Path $root 'config.local.json'
if (-not (Test-Path $cfgPath)) {
  $cfgPath = Join-Path $root 'config.example.json'
}
$cfg = Get-Content $cfgPath -Raw -Encoding UTF8 | ConvertFrom-Json

# 自动探测 Pythonw
$pywCandidates = @(
  (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source,
  "$env:LOCALAPPDATA\Programs\Python\Python313\pythonw.exe",
  "$env:LOCALAPPDATA\Programs\Python\Python312\pythonw.exe",
  "$env:LOCALAPPDATA\Programs\Python\Python311\pythonw.exe",
  (Get-Command python.exe -ErrorAction SilentlyContinue).Source
)
$pyw = $pywCandidates | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
if (-not $pyw) {
  Write-Error "未找到 Python 运行时，请先安装 Python 3.11+。"
  exit 1
}

# 自动探测 Mihomo 内核
$mihomoConfigured = if ($cfg.paths.mihomo_exe) { [Environment]::ExpandEnvironmentVariables($cfg.paths.mihomo_exe) } else { "" }
$mihomoCandidates = @(
  $mihomoConfigured,
  "C:\Program Files\Clash Verge\verge-mihomo.exe",
  "C:\Program Files\Clash Verge\clash-verge-mihomo.exe",
  "$env:LOCALAPPDATA\Programs\Clash Verge\verge-mihomo.exe",
  "$env:LOCALAPPDATA\Programs\mihomo\mihomo.exe"
)
$mihomo = $mihomoCandidates | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1

function Test-PortListening($port) {
  (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) -ne $null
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

# 1. 按配置拉起受控代理内核（仅当对应配置文件真实存在时）
if ($mihomo) {
  foreach ($ch in $cfg.channels) {
    if (-not $ch.managed) { continue }
    $port = [int]$ch.port
    $relCfg = if ($ch.config_path) { [Environment]::ExpandEnvironmentVariables($ch.config_path) } else { "runtime/$($ch.id)/config.yaml" }
    $yamlPath = if ([System.IO.Path]::IsPathRooted($relCfg)) { $relCfg } else { Join-Path $root $relCfg }
    $rtDir = Split-Path -Parent $yamlPath
    if ((Test-Path $yamlPath) -and (-not (Test-PortListening $port))) {
      $logPath = Join-Path $rtDir 'run.log'
      Start-HiddenDetached -FilePath $mihomo -ArgumentList @('-d', $rtDir, '-f', $yamlPath) -WorkingDirectory $rtDir -LogPath $logPath
      for ($i = 0; $i -lt 15; $i++) {
        if (Test-PortListening $port) { break }
        Start-Sleep -Milliseconds 200
      }
    }
  }
}

# 2. 拉起总控面板服务
$panelPort = if ($cfg.panel.port) { [int]$cfg.panel.port } else { 7788 }
if (-not (Test-PortListening $panelPort)) {
  Start-HiddenDetached -FilePath $pyw -ArgumentList @('-m', 'src.server') -WorkingDirectory $root
  for ($i = 0; $i -lt 20; $i++) {
    if (Test-PortListening $panelPort) { break }
    Start-Sleep -Milliseconds 200
  }
}

# 3. 拉起屏幕右侧悬浮状态条
$dockRunning = Get-CimInstance Win32_Process -Filter "Name LIKE 'python%'" |
  Where-Object { $_.CommandLine -match 'src\.floating_dock' }
if (-not $dockRunning) {
  Start-HiddenDetached -FilePath $pyw -ArgumentList @('-m', 'src.floating_dock') -WorkingDirectory $root
}
