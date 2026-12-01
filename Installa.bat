@echo off
rem Installa numpy e pillow dalla cartella "pacchetti", senza internet.
rem Lo chiamano da soli gli altri .bat la prima volta; si puo' anche aprire con un doppio clic.
setlocal
cd /d "%~dp0"
where py >nul 2>nul && (set "PY=py -3") || (set "PY=python")
%PY% --version >nul 2>nul
if errorlevel 1 (
  echo Python non c'e'. Installalo da python.org con "Windows installer ^(64-bit^)"
  echo e spunta "Add python.exe to PATH".
  pause
  exit /b 1
)
echo Installo numpy e pillow dalla cartella pacchetti, senza internet...
%PY% -m pip install --no-index --find-links "%~dp0pacchetti" --disable-pip-version-check numpy pillow
%PY% -c "import numpy, PIL" >nul 2>nul
if errorlevel 1 (
  echo.
  echo ERRORE: numpy e pillow non si sono installati.
  echo Nella cartella pacchetti ci sono le versioni per Python 3.14 e 3.15 a 64 bit. Questo e':
  %PY% --version
  pause
  exit /b 1
)
echo Fatto.
if not "%~1"=="auto" pause
exit /b 0
