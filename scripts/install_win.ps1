# ary-ProxyMax · Windows 一键自检与环境安装脚本
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

Write-Host "=== ary-ProxyMax Windows 环境自检与安装 ===" -ForegroundColor Cyan

# 1. 检测基础 Python 3.11+
$basePy = $null
foreach ($cmd in @('python.exe', 'py.exe')) {
  $found = Get-Command $cmd -ErrorAction SilentlyContinue
  if ($found) {
    $basePy = $found.Source
    break
  }
}
if (-not $basePy) {
  foreach ($ver in @('Python313', 'Python312', 'Python311')) {
    $cand = "$env:LOCALAPPDATA\Programs\Python\$ver\python.exe"
    if (Test-Path $cand) { $basePy = $cand; break }
  }
}
if (-not $basePy) {
  Write-Host "[失败] 未检测到 Python 3.11+，请先前往 python.org 安装 Python（勾选 Add Python to PATH）。" -ForegroundColor Red
  exit 1
}

$pyVerOk = & $basePy -c "import sys; print(1 if sys.version_info >= (3, 11) else 0)"
if ($pyVerOk.Trim() -ne '1') {
  $verTxt = & $basePy --version
  Write-Host "[失败] 当前 Python 版本过低（$verTxt），请升级至 Python 3.11 或以上。" -ForegroundColor Red
  exit 1
}
Write-Host "[通过] 基础 Python 就绪：$basePy" -ForegroundColor Green

# 2. 创建/复用本地虚拟环境 .venv 并安装依赖
$venvPy = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path $venvPy)) {
  Write-Host "[进行中] 正在创建独立虚拟环境 .venv ..."
  & $basePy -m venv (Join-Path $root '.venv')
}

Write-Host "[进行中] 正在安装/校验依赖（requirements.txt）..."
& $venvPy -m pip install --upgrade pip -q
& $venvPy -m pip install -r (Join-Path $root 'requirements.txt')
Write-Host "[通过] Python 依赖安装完成。" -ForegroundColor Green

# 3. 校验 config.local.json
$localCfg = Join-Path $root 'config.local.json'
if (Test-Path $localCfg) {
  try {
    Get-Content $localCfg -Raw -Encoding UTF8 | ConvertFrom-Json | Out-Null
    Write-Host "[通过] config.local.json 格式合法。" -ForegroundColor Green
  } catch {
    Write-Host "[警告] config.local.json 格式非法，启动前请修复：$($_.Exception.Message)" -ForegroundColor Yellow
  }
} else {
  Write-Host "[提示] 尚未创建 config.local.json：可先运行一次直接体验，或复制 config.example.json 为 config.local.json。" -ForegroundColor Yellow
}

# 4. 只读探测 Chrome 与 Mihomo
$envJson = & $venvPy (Join-Path $root 'scripts\detect_env.py') | ConvertFrom-Json
if ($envJson.chrome_exe) {
  Write-Host "[通过] 检测到 Google Chrome：$($envJson.chrome_exe)" -ForegroundColor Green
} else {
  Write-Host "[警告] 未自动探测到 Chrome，请确认已安装 Google Chrome。" -ForegroundColor Yellow
}
if ($envJson.mihomo_exe) {
  Write-Host "[通过] 检测到 Mihomo 内核：$($envJson.mihomo_exe)" -ForegroundColor Green
} else {
  Write-Host "[提示] 未自动探测到 Clash Verge / Mihomo 内核；若需由本工具管理代理节点，请先安装 Clash Verge 或在配置中指定 paths.mihomo_exe。" -ForegroundColor Yellow
}

Write-Host "`n下一步：执行以下任一命令启动并打开总控台：" -ForegroundColor Cyan
Write-Host "  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\start_all.ps1"
Write-Host "  或双击 scripts\open_dashboard.vbs"
