@echo off
chcp 65001 >nul
cd /d %~dp0

if not exist .venv (
    echo NotaireAI n est pas encore installe.
    echo Double-clique d abord sur install.bat
    pause
    exit /b 1
)

REM Lance le serveur dans une nouvelle fenetre MINIMISEE (visible dans la barre des taches).
start "NotaireAI (ne pas fermer cette fenetre)" /MIN cmd /c ^
    .venv\Scripts\python.exe -m uvicorn backend.main:app --port 8765 --log-level warning

REM Attend que le serveur ecoute vraiment sur le port 8765 (max 30s).
set /a tries=0
:wait_loop
set /a tries+=1
if %tries% GTR 30 goto open_browser
timeout /t 1 /nobreak >nul
netstat -an | findstr ":8765" | findstr "LISTENING" >nul
if errorlevel 1 goto wait_loop

:open_browser
REM Le serveur est pret (ou on a attendu 30s). Ouvre le navigateur par defaut.
start "" http://localhost:8765
exit
