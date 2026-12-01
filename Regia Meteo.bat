@echo off
rem Apre la Regia Meteo: controlla i dati di oggi, crea il meteo e lo invia al Dalet.
cd /d "%~dp0"
where py >nul 2>nul && (set "PY=py -3" & set "PYW=pyw -3") || (set "PY=python" & set "PYW=pythonw")
if exist "%~dp0pacchetti" %PY% -c "import numpy, PIL" >nul 2>nul || call "%~dp0Installa.bat" auto || exit /b 1
%PY% -c "import numpy, PIL, tkinter" >nul 2>nul
if errorlevel 1 (
  echo Manca Python, numpy e pillow oppure la parte grafica di Python ^(tkinter^).
  echo Installa Python da python.org con "Windows installer ^(64-bit^)", poi riapri questo file.
  pause
  exit /b 1
)
start "" %PYW% regia_meteo.py
