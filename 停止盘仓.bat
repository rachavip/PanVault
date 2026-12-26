@echo off
chcp 65001 >nul
title 停止盘仓 (端口 8766)
echo 正在停止盘仓服务（端口 8766）...
for /f "tokens=5" %%a in ('netstat -ano ^| findstr :8766 ^| findstr LISTENING') do taskkill /F /PID %%a >nul 2>&1
echo 已停止。按任意键关闭窗口。
pause >nul
