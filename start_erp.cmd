@echo off
setlocal
cd /d "%~dp0"
if not exist "wsgi.py" (
    cd /d "C:\Users\Acer\OneDrive\Desktop\CDG"
)

if exist "C:\Users\Acer\PostgreSQL\pgsql\bin\pg_ctl.exe" (
    "C:\Users\Acer\PostgreSQL\pgsql\bin\pg_ctl.exe" -D "C:\Users\Acer\PostgreSQL\data" status >nul 2>&1
    if errorlevel 1 (
        echo Iniciando PostgreSQL 16...
        "C:\Users\Acer\PostgreSQL\pgsql\bin\pg_ctl.exe" -D "C:\Users\Acer\PostgreSQL\data" -l "C:\Users\Acer\PostgreSQL\pg.log" start
    )
)

echo Iniciando Jardines de la Costa ERP en http://localhost:5000 (red local: puerto 5000)...
".venv\Scripts\python.exe" -m waitress --listen=0.0.0.0:5000 --threads=8 wsgi:app
if errorlevel 1 (
    echo.
    echo Ocurrio un error al iniciar el servidor.
    pause
)
