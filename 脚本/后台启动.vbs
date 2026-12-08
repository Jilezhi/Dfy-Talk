'
' 大肥鱼 Talk · 开机自启（只进托盘，不弹面板）
'
' 跟「打开大肥鱼.vbs」的唯一区别是多了 --tray：
' 窗口照样创建，但一开始就是隐藏的，开场只留右下角托盘图标。
' 想用面板就双击桌面快捷方式（或者右键托盘「打开面板」）。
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
sh.Run """" & exe & """ --tray", 0, False
