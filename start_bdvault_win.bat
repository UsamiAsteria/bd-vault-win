@echo off
chcp 65001 >nul
setlocal EnableExtensions

title BD-VAULT Windows 蓝光冷备控制台
set "APP_DIR=%~dp0"
if "%BDVAULT_PORT%"=="" set "BDVAULT_PORT=18080"
if "%BDVAULT_HOST%"=="" set "BDVAULT_HOST=127.0.0.1"
set "OPEN_HOST=%BDVAULT_HOST%"
if "%OPEN_HOST%"=="0.0.0.0" set "OPEN_HOST=127.0.0.1"
set "URL=http://%OPEN_HOST%:%BDVAULT_PORT%"

set "PY_CMD="
py -3 -c "import sys" >nul 2>&1
if not errorlevel 1 set "PY_CMD=py -3"
if not "%PY_CMD%"=="" goto :found_py
python -c "import sys" >nul 2>&1
if not errorlevel 1 set "PY_CMD=python"
:found_py
if "%PY_CMD%"=="" (
    echo [ERROR] 未检测到可用 Python 3（已排除商店占位符），请先安装 Python 3 并加入 PATH。
    pause
    exit /b 1
)

echo ========================================================
echo   BD-VAULT Windows 蓝光冷备控制台
echo   访问地址: %URL%
echo   按 Ctrl+C 或关闭本窗口可停止服务
echo ========================================================

powershell -NoProfile -WindowStyle Hidden -Command "$ok=$false; try { $c=New-Object System.Net.Sockets.TcpClient; $c.Connect('%OPEN_HOST%', %BDVAULT_PORT%); $c.Close(); $ok=$true } catch {}; if ($ok) { exit 0 } else { exit 1 }"
if not errorlevel 1 (
    echo [INFO] 检测到服务已在 %URL% 运行，直接打开浏览器...
    start "" "%URL%"
    exit /b 0
)

start "" /b powershell -NoProfile -WindowStyle Hidden -Command "for($i=0;$i -lt 40;$i++){ try { $c=New-Object System.Net.Sockets.TcpClient; $c.Connect('%OPEN_HOST%', %BDVAULT_PORT%); $c.Close(); Start-Process '%URL%'; break } catch { Start-Sleep -Milliseconds 300 } }"

%PY_CMD% "%APP_DIR%app\server.py"
if errorlevel 1 (
    echo.
    echo [ERROR] BD-VAULT 服务端异常退出，错误码: %errorlevel%
    pause
)
endlocal
