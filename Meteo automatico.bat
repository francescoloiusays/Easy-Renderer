@echo off
rem Per l'Utilita' di pianificazione di Windows: aspetta i dati, crea il meteo e lo invia al Dalet.
rem Uso:  "Meteo automatico.bat" 19 19:15     edizione, ora oltre la quale smette di aspettare i dati
rem Esce con 0 = inviato (o gia' inviato oggi), 1 = errore, 2 = dati non arrivati, 3 = creato ma da controllare,
rem 4 = creato ma la cartella del Dalet non ha risposto nemmeno riprovando (ogni 30 s per almeno 10 minuti).
cd /d "%~dp0"
where py >nul 2>nul && (set "PY=py -3") || (set "PY=python")
if exist "%~dp0pacchetti" %PY% -c "import numpy, PIL" >nul 2>nul || call "%~dp0Installa.bat" auto || exit /b 1
set "EDIZIONE=%~1"
if "%EDIZIONE%"=="" set "EDIZIONE=19"
set "FINO="
if not "%~2"=="" set "FINO=--fino %~2"
%PY% regia_meteo.py automatico --edizione %EDIZIONE% %FINO%
exit /b %errorlevel%
