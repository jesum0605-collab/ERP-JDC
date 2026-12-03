@echo off
setlocal
cd /d "%~dp0"
set "TRUST_PROXY=1"
set "SESSION_COOKIE_SECURE=1"
set "CADDY_EXE=%~dp0instance\https\bin\caddy.exe"

if not exist ".venv\Scripts\python.exe" (
    echo No se encontro el entorno virtual .venv.
    pause
    exit /b 1
)
if not exist "%CADDY_EXE%" (
    echo No se encontro Caddy en instance\https\bin\caddy.exe.
    pause
    exit /b 1
)

curl.exe --silent --fail --max-time 2 http://127.0.0.1:5000/healthz >nul 2>&1
if not errorlevel 1 set "APP_ALREADY_RUNNING=1"

curl.exe --silent --fail --max-time 2 http://127.0.0.1:2019/config/ >nul 2>&1
if not errorlevel 1 set "CADDY_ALREADY_RUNNING=1"

"%CADDY_EXE%" validate --config "%~dp0Caddyfile" --adapter caddyfile
if errorlevel 1 (
    echo La configuracion HTTPS no es valida. Revisa el mensaje anterior.
    pause
    exit /b 1
)

if defined CADDY_ALREADY_RUNNING (
    "%CADDY_EXE%" reload --config "%~dp0Caddyfile" --adapter caddyfile
    if errorlevel 1 (
        echo No se pudo recargar Caddy. Revisa su ventana minimizada.
        pause
        exit /b 1
    )
) else (
    start "RAIZ - HTTPS local" /min "%CADDY_EXE%" run --config "%~dp0Caddyfile" --adapter caddyfile
    timeout /t 2 /nobreak >nul
)
echo Acceso seguro: https://192.168.18.50
echo Este acceso funciona dentro de la red Wi-Fi local.
echo.
if defined APP_ALREADY_RUNNING (
    echo Se reutiliza el servidor ERP que ya estaba activo.
    echo Para aplicar las cookies seguras, detén ese proceso y vuelve a ejecutar este lanzador.
    pause
    exit /b 0
)
".venv\Scripts\python.exe" -m waitress --listen=127.0.0.1:5000 wsgi:app
set "SERVER_EXIT=%ERRORLEVEL%"
echo El servidor ERP se detuvo con codigo %SERVER_EXIT%.
pause
exit /b %SERVER_EXIT%
