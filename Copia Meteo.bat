@echo off
rem Copia il meteo dalla cartella di destinazione della Regia Meteo in un'altra cartella
rem e toglie dalla prima il suo file .txt. Il meteo nella prima cartella resta dov'e'.
rem La prima volta chiede in quale cartella copiare. Per cambiarla:  "Copia Meteo.bat" --scegli
rem Per l'Utilita' di pianificazione (senza finestre e senza attese):  "Copia Meteo.bat" --zitto
cd /d "%~dp0"
where py >nul 2>nul && (set "PY=py -3") || (set "PY=python")
%PY% copia_meteo.py %*
set "ESITO=%errorlevel%"
echo %* | find "--zitto" >nul && exit /b %ESITO%
if not "%ESITO%"=="0" (
  echo.
  echo Qualcosa non e' riuscito: i dettagli sono in copia_meteo.log
  pause
  exit /b %ESITO%
)
timeout /t 6 >nul
exit /b 0
