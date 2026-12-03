@echo off
setlocal
cd /d "%~dp0"
set "CA_FILE=%~dp0instance\https\RAIZ-CA-Local.cer"
if not exist "%CA_FILE%" (
    echo No se encontro el certificado publico. Ejecuta exportar_certificado_iphone.ps1 primero.
    pause
    exit /b 1
)
certutil.exe -user -addstore -f Root "%CA_FILE%"
if errorlevel 1 (
    echo Windows no pudo agregar el certificado al almacen del usuario actual.
    pause
    exit /b 1
)
echo Certificado local agregado para este usuario de Windows.
echo Cierra y vuelve a abrir Safari/Chrome/Edge para que recarguen la confianza.
pause
