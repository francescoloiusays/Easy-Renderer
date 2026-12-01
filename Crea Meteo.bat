@echo off
rem Crea solo il file del meteo dal progetto Aston, senza Brainstorm e senza inviarlo al Dalet.
rem Uso: doppio clic (edizione 19)  oppure  "Crea Meteo.bat" 14
rem Se il progetto non e' qui, lo cerca da solo: quello scelto nella Regia Meteo, accanto a questa
rem cartella, sul Desktop, nei Documenti. Per indicarlo a mano, cambia PROGETTO qui sotto.
set "PROGETTO=%~dp0..\METEO LOMBARDIA"
set "EDIZIONE=%~1"
if "%EDIZIONE%"=="" set "EDIZIONE=19"
cd /d "%~dp0"
where py >nul 2>nul && (set "PY=py -3") || (set "PY=python")
if exist "%~dp0pacchetti" %PY% -c "import numpy, PIL" >nul 2>nul || call "%~dp0Installa.bat" auto || exit /b 1
%PY% crea_meteo.py --progetto "%PROGETTO%" --edizione %EDIZIONE%
if errorlevel 1 (
  echo.
  echo ERRORE: il file non e' stato creato. I dettagli sono in crea_meteo.log
)
pause
