@echo off
title 资源仓库 - 手动同步一次
cd /d "%~dp0"

set PYEXE=%USERPROFILE%\.workbuddy\binaries\python\versions\3.13.12\python.exe
if not exist "%PYEXE%" set PYEXE=%LOCALAPPDATA%\Programs\Python\Python313\python.exe
if not exist "%PYEXE%" set PYEXE=%LOCALAPPDATA%\Programs\Python\Python312\python.exe
if not exist "%PYEXE%" set PYEXE=python

echo ========================================
echo    资源仓库 - 手动同步一次
echo ========================================
echo.
echo    正在从金山文档抓取 11 张表，约 1~2 分钟...
echo    平时不用点这个 - 查询界面开着会自动同步。
echo.

"%PYEXE%" fetch.py

echo.
echo ----------------------------------------
echo 完成。按任意键关闭窗口。
pause >nul
