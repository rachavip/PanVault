@echo off
title 资源仓库查询系统（保持本窗口，关闭即停止）
cd /d "%~dp0"

rem ---- 找 python.exe：优先 WorkBuddy 自带的，再找系统装的 ----
set PYEXE=%USERPROFILE%\.workbuddy\binaries\python\versions\3.13.12\python.exe
if not exist "%PYEXE%" set PYEXE=%LOCALAPPDATA%\Programs\Python\Python313\python.exe
if not exist "%PYEXE%" set PYEXE=%LOCALAPPDATA%\Programs\Python\Python312\python.exe
if not exist "%PYEXE%" set PYEXE=python

echo ========================================
echo    资源仓库 - 本地查询系统
echo ========================================
echo.
echo    * 浏览器会自动打开查询页面
echo    * 每 6 小时自动从金山文档同步一次
echo    * 也可以随时点界面右上角的「同步上游」
echo.
echo    这个窗口别关 - 关了服务和自动同步就停了。
echo ----------------------------------------
echo.

"%PYEXE%" serve.py

echo.
echo 服务已停止。按任意键关闭。
pause >nul
