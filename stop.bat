@echo off
chcp 65001 >nul
title NotaireAI - Arrêt

REM Trouve le PID du processus qui écoute sur le port 8765 et le tue
set "PID="
for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":8765" ^| findstr "LISTENING"') do (
    set "PID=%%a"
)

if defined PID (
    taskkill /PID %PID% /F /T >nul 2>&1
    echo NotaireAI arrêté.
) else (
    echo NotaireAI n'est pas en cours d'exécution.
)

REM Ferme automatiquement après 2 secondes
timeout /t 2 /nobreak >nul
exit
