@echo off
title 安装 NapCat 开机任务（需要管理员权限）
echo.
echo  这个脚本会注册一个计划任务，让 NapCat 在每次开机登录时
echo  自动以「最高权限」启动（不用每次点 UAC）。
echo.
echo  只需要执行一次。请确认窗口标题写着"管理员"。
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0安装开机任务.ps1"
echo.
pause
