'
' 大肥鱼 Talk · 桌面启动器
'
' 直接跑同目录的「大肥鱼 Talk.exe」：它已经是打包好的独立程序，
' 不用再传 main.py，也不用 PYTHONHOME。
'
' 程序已经在跑时，外壳会把面板叫到最前然后自己退出，所以双击永远是秒开。
Option Explicit
Dim fso, sh, here, root, exe

Set fso = CreateObject("Scripting.FileSystemObject")
Set sh  = CreateObject("WScript.Shell")

here = fso.GetParentFolderName(WScript.ScriptFullName)
' 脚本放在 脚本\ 子目录里，exe 在上一级；老的平铺结构也认。
root = fso.GetParentFolderName(here)
exe  = root & "\大肥鱼 Talk.exe"
If Not fso.FileExists(exe) Then root = here
If Not fso.FileExists(exe) Then exe = here & "\大肥鱼 Talk.exe"

If Not fso.FileExists(exe) Then WScript.Quit 0

sh.CurrentDirectory = root
sh.Run """" & exe & """", 1, False
