# 安全停止 ary-ProxyMax 托管的进程（绝不触碰系统代理、其他软件或 Chrome 窗口）
$ErrorActionPreference = 'SilentlyContinue'
$root = Split-Path -Parent $PSScriptRoot
$rtEscaped = [Regex]::Escape((Join-Path $root 'runtime'))

Get-CimInstance Win32_Process | Where-Object {
  ($_.CommandLine -match 'src\.server' -or $_.CommandLine -match 'src\.floating_dock') -and
  $_.CommandLine -match 'python'
} | ForEach-Object {
  Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
}

Get-CimInstance Win32_Process -Filter "Name='verge-mihomo.exe' OR Name='mihomo.exe'" | Where-Object {
  $_.CommandLine -match $rtEscaped
} | ForEach-Object {
  Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
}
Write-Output "ary-ProxyMax 相关托管进程已安全停止。"
