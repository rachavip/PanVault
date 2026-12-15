@echo off
title 资源仓库 - 扫码登录
cd /d "%~dp0"

echo ========================================
echo    重新登录 WPS 账号（凭证过期时用）
echo ========================================
echo.
echo 即将打开浏览器，请用手机扫码完成登录。
echo 登录窗口会在成功后退回，凭证自动保存。
echo 有效期通常 7~30 天，到期再扫一次即可。
echo.
echo 提示：查询界面里凭证过期时，横幅上也有个「扫码登录」按钮，
echo       点它效果一样，扫完会自动继续抓取，不用走这个文件。
echo.

"C:\Users\Administrator\.local\bin\kdocs-cli.exe" auth login --oauth-timeout 600000

echo.
echo ----------------------------------------
echo 登录流程结束。按任意键关闭。
pause >nul
