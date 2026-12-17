Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
scriptsDir = fso.GetParentFolderName(WScript.ScriptFullName)
rootDir = fso.GetParentFolderName(scriptsDir)
psScript = fso.BuildPath(scriptsDir, "start_all.ps1")

panelPort = "7788"
localCfg = fso.BuildPath(rootDir, "config.local.json")
If fso.FileExists(localCfg) Then
  On Error Resume Next
  Set stream = fso.OpenTextFile(localCfg, 1, False, -1)
  If Err.Number = 0 Then
    txt = stream.ReadAll
    stream.Close
    Set re = New RegExp
    re.Pattern = """panel""\s*:\s*\{[^}]*""port""\s*:\s*(\d+)"
    re.IgnoreCase = True
    If re.Test(txt) Then
      panelPort = re.Execute(txt)(0).SubMatches(0)
    End If
  End If
  Err.Clear
  On Error GoTo 0
End If

exitCode = sh.Run("powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File """ & psScript & """", 0, True)
If exitCode = 0 Then
  sh.Run "http://127.0.0.1:" & panelPort, 1, False
Else
  MsgBox "ary-ProxyMax 启动失败，请查看 logs\server_startup.log 或运行 scripts\install_win.ps1 检查环境。", 16, "ary-ProxyMax 启动提示"
End If
