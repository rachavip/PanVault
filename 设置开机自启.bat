@echo off
title 资源仓库 - 设置开机自启
cd /d "%~dp0"

set STARTUP=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup

echo ========================================
echo    设置开机自动启动
echo ========================================
echo.
echo 会在开机启动文件夹里放一个入口：
echo    %STARTUP%
echo.
echo 开机后自动启动「资源仓库查询系统」：
echo    - 后台服务 + 每 6 小时自动同步
echo    - 会自己弹出查询页面
echo.
echo 想取消，删掉启动文件夹里那个「资源仓库.lnk」就行。
echo.

choice /C YN /M "确认设置开机自启"
if errorlevel 2 goto cancel

powershell -NoProfile -Command "$s=(New-Object -ComObject WScript.Shell);$lnk=$s.CreateShortcut('%STARTUP%\资源仓库.lnk');$lnk.TargetPath='%~dp0打开查询界面.bat';$lnk.WorkingDirectory='%~dp0';$lnk.Description='资源仓库查询系统';$lnk.Save()"

if exist "%STARTUP%\资源仓库.lnk" (
    echo.
    echo    OK 已设置开机自启
    echo.
    choice /C YN /M "现在就启动一次？"
    if errorlevel 2 goto done
    start "" "%~dp0打开查询界面.bat"
    echo    已启动
) else (
    echo.
    echo    X 设置失败。可以手动把「打开查询界面.bat」的快捷方式
    echo      拖进这个文件夹：
    echo      %STARTUP%
)
goto done

:cancel
echo.
echo 已取消。

:done
echo.
echo ----------------------------------------
echo 按任意键关闭窗口。
pause >nul
