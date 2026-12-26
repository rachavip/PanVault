@echo off
chcp 65001 >nul
title PanVault 盘仓 · Windows 本地版 (端口 8766)
cd /d "%~dp0"
echo ================================================
echo   PanVault 盘仓 v3.2.0 · Windows 本地版
echo   端口: 8766   后台设置: http://127.0.0.1:8766/settings
echo   浏览器将在 2 秒后自动打开查询页面
echo   注意: 这个黑窗口不要关，关了服务就停
echo ================================================
start /b cmd /c "timeout /t 2 >nul & start "" http://127.0.0.1:8766/"
python serve.py --port 8766
echo.
echo 服务已退出。按任意键关闭窗口。
pause >nul
