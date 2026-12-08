' 大肥鱼 Talk · 静默启动 NapCat
'
' 为什么要有这个：NapCatWinBootMain.exe 是控制台程序，计划任务直接跑它会留一个黑窗口，
' 关掉那个窗口就等于杀掉 QQ 和 NapCat。这里用 WScript.Shell.Run(..., 0, False)
' 让它的窗口不可见地跑起来，日志照常写到 NapCat 自己的目录里。
'
' QQ 号：命令行第一个参数优先；没传就读 agent\qq-bridge\.env 里的 BOT_QQ。
' NapCat 目录：先找 NapCat.52230.Shell，找不到就扫 NapCat*.Shell（用户自己装的
'   版本名可能不同）；一个都没有就写日志说"还没装 NapCat"。
' 出错会写进 本目录\NapCat启动日志.txt，便于排查（静默模式下看不到任何提示）。
Option Explicit
Dim fso, sh, boot, dir, bot, errFile, here, root, envPath, line, key, val, fr
Dim installer, sub_

Set fso = CreateObject("Scripting.FileSystemObject")
here = fso.GetParentFolderName(WScript.ScriptFullName)
errFile = here & "\NapCat启动日志.txt"

Sub Fail(msg)
    Dim f
    On Error Resume Next
    Set f = fso.OpenTextFile(errFile, 8, True)
    f.WriteLine Now & "  " & msg
    f.Close
End Sub

root = fso.GetParentFolderName(here)
If Not fso.FolderExists(root & "\agent") Then root = here

bot = ""
If WScript.Arguments.Count > 0 Then bot = Trim(WScript.Arguments(0))

If bot = "" Then
    envPath = root & "\agent\qq-bridge\.env"
    If fso.FileExists(envPath) Then
        On Error Resume Next
        Set fr = fso.OpenTextFile(envPath, 1, False)
        Do While Not fr.AtEndOfStream
            line = Trim(fr.ReadLine)
            If InStr(line, "=") > 0 Then
                key = Trim(Left(line, InStr(line, "=") - 1))
                val = Trim(Mid(line, InStr(line, "=") + 1))
                If key = "BOT_QQ" Then bot = val
            End If
        Loop
        fr.Close
        On Error GoTo 0
    End If
End If

If bot = "" Then
    Fail "没有 QQ 号：命令行没传，.env 里也没有 BOT_QQ"
    WScript.Quit 1
End If

installer = root & "\agent\qq-bridge\napcat\_installer"
boot = installer & "\NapCat.52230.Shell\NapCatWinBootMain.exe"

If Not fso.FileExists(boot) Then
    boot = ""
    If fso.FolderExists(installer) Then
        On Error Resume Next
        For Each sub_ In fso.GetFolder(installer).SubFolders
            If LCase(Right(sub_.Name, 6)) = ".shell" Then
                If fso.FileExists(sub_.Path & "\NapCatWinBootMain.exe") Then
                    boot = sub_.Path & "\NapCatWinBootMain.exe"
                End If
            End If
        Next
        On Error GoTo 0
    End If
End If

If boot = "" Or Not fso.FileExists(boot) Then
    Fail "还没装 NapCat（" & installer & " 下没有 NapCat*.Shell）。先运行同目录的 NapCatInstaller.exe 装 QQ 和 NapCat"
    WScript.Quit 2
End If
dir = fso.GetParentFolderName(boot)

On Error Resume Next
Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = dir
sh.Run """" & boot & """ " & bot, 0, False
If Err.Number <> 0 Then
    Fail "启动失败（" & Err.Number & "）：" & Err.Description
    WScript.Quit 3
End If
