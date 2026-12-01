@echo off
rem Copia Meteo in ascolto: resta aperto, guarda la cartella di destinazione della Regia Meteo e,
rem appena arriva un meteo nuovo (con il suo .txt), lo copia nell'altra cartella e toglie il .txt.
rem Per fermarlo si chiude questa finestra. Ne gira uno solo alla volta.
rem Per farlo partire insieme a Windows: metti un collegamento a questo file nella cartella
rem che si apre con  Win+R  ->  shell:startup
title Copia Meteo - in ascolto
cd /d "%~dp0"
where py >nul 2>nul && (set "PY=py -3") || (set "PY=python")
%PY% copia_meteo.py --sorveglia %*
if errorlevel 1 (
  echo.
  echo Qualcosa non e' riuscito: i dettagli sono in copia_meteo.log
  pause
)
