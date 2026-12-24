@echo off
setlocal
cd /d "%~dp0"
if not exist "wsgi.py" (
    cd /d "C:\Users\Acer\OneDrive\Desktop\CDG"
)

set "PG_BIN=C:\Users\Acer\PostgreSQL\pgsql\bin"
set "PG_DATA=C:\Users\Acer\PostgreSQL\data"
set "PG_LOG=C:\Users\Acer\PostgreSQL\pg.log"

if exist "%PG_BIN%\pg_ctl.exe" (
    "%PG_BIN%\pg_ctl.exe" -D "%PG_DATA%" status >nul 2>&1
    if errorlevel 1 (
        tasklist /FI "IMAGENAME eq postgres.exe" 2>nul | find /I "postgres.exe" >nul
        if errorlevel 1 (
            if exist "%PG_DATA%\postmaster.pid" (
                del /F /Q "%PG_DATA%\postmaster.pid" >nul 2>&1
            )
        )
        echo Iniciando PostgreSQL 16...
        powershell -NoProfile -Command "Start-Process -FilePath '%PG_BIN%\pg_ctl.exe' -ArgumentList '-D','%PG_DATA%','-l','%PG_LOG%','start' -WindowStyle Hidden"
        for /L %%i in (1,1,20) do (
            "%PG_BIN%\pg_isready.exe" -h 127.0.0.1 -p 5432 -q >nul 2>&1
            if not errorlevel 1 goto :pg_ready
            timeout /t 1 /nobreak >nul
        )
    )
)

:pg_ready
:run_waitress
echo.
echo Iniciando Jardines de la Costa ERP en http://localhost:5000 (red local: puerto 5000)...
echo Tip: presiona Ctrl+C y responde N para reiniciar Waitress sin cerrar la ventana.
".venv\Scripts\python.exe" -m waitress --listen=0.0.0.0:5000 --threads=8 wsgi:app
if errorlevel 1 (
    echo.
    echo Ocurrio un error al iniciar el servidor.
    choice /C RN /M "Presiona R para reintentar o N para salir"
    if errorlevel 2 exit /b 1
    goto :run_waitress
)
echo.
echo Reiniciando Waitress en 1 segundo...
timeout /t 1 /nobreak >nul
goto :run_waitress
