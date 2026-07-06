@echo off
chcp 65001 >nul
title NotaireAI - Installation
cd /d %~dp0

echo.
echo ========================================
echo   NotaireAI - Installation automatique
echo ========================================
echo.

REM ----- 1. Detection Python -----
set "PYEXE="
where python >nul 2>&1
if not errorlevel 1 set "PYEXE=python"
if defined PYEXE goto python_ok

where py >nul 2>&1
if not errorlevel 1 set "PYEXE=py -3"
if defined PYEXE goto python_ok

REM Pas de Python — winget
echo [!] Python n est pas detecte.
echo Tentative d installation via winget...
echo.
where winget >nul 2>&1
if errorlevel 1 goto winget_missing
winget install -e --id Python.Python.3.12 --silent --accept-source-agreements --accept-package-agreements
echo.

REM Re-detection
where python >nul 2>&1
if not errorlevel 1 set "PYEXE=python"
if defined PYEXE goto python_ok

where py >nul 2>&1
if not errorlevel 1 set "PYEXE=py -3"
if defined PYEXE goto python_ok

echo Python a ete installe mais n est pas encore visible dans cette fenetre.
echo FERME cette fenetre et OUVRE-en une nouvelle, puis relance install.bat.
pause
exit /b 0

:winget_missing
echo Winget n est pas disponible sur cet ordinateur.
echo.
echo Installation manuelle de Python :
echo   1. Va sur https://www.python.org/downloads/
echo   2. Telecharge Python 3.11 ou 3.12
echo   3. COCHE "Add Python to PATH" pendant l installation
echo   4. Relance install.bat
echo.
start https://www.python.org/downloads/
pause
exit /b 1

:python_ok
for /f "tokens=2 delims= " %%v in ('%PYEXE% --version 2^>^&1') do set PYVER=%%v
echo [OK] Python %PYVER% detecte (commande : %PYEXE%).
echo.

REM ----- 2. Creation venv -----
if exist .venv goto venv_present
echo Creation de l environnement Python local...
%PYEXE% -m venv .venv
if errorlevel 1 goto venv_fail
echo [OK] Environnement Python cree.
goto venv_done

:venv_present
echo [OK] Environnement Python deja present.
goto venv_done

:venv_fail
echo Echec creation venv. Verifie les droits sur ce dossier.
pause
exit /b 1

:venv_done
echo.

REM ----- 3. Installation des dependances -----
echo Installation des dependances Python (1-2 minutes)...
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip --quiet
pip install -q -r requirements.txt
if errorlevel 1 goto pip_fail
echo [OK] Dependances installees.
echo.
goto pip_done

:pip_fail
echo Erreur lors de l installation des dependances.
pause
exit /b 1

:pip_done

REM ----- 4. Fichier .env -----
if exist .env goto env_done
if not exist .env.share goto env_copy_example
copy .env.share .env >nul
echo [OK] Fichier .env cree a partir de .env.share
goto env_done

:env_copy_example
copy .env.example .env >nul
echo [!] .env cree a partir de .env.example.
echo     Edite .env pour ajouter ta cle Anthropic.

:env_done
echo.

REM ----- 5. Raccourcis Bureau -----
echo Creation des raccourcis sur le Bureau...
powershell -NoProfile -Command "& { $desk = [Environment]::GetFolderPath('Desktop'); $here = '%~dp0'.TrimEnd('\'); $sh = New-Object -ComObject WScript.Shell; $s = $sh.CreateShortcut(\"$desk\NotaireAI.lnk\"); $s.TargetPath = \"$here\run.bat\"; $s.WorkingDirectory = $here; $s.IconLocation = \"$env:SystemRoot\System32\shell32.dll,16\"; $s.WindowStyle = 7; $s.Save(); $s2 = $sh.CreateShortcut(\"$desk\Arreter NotaireAI.lnk\"); $s2.TargetPath = \"$here\stop.bat\"; $s2.WorkingDirectory = $here; $s2.IconLocation = \"$env:SystemRoot\System32\shell32.dll,131\"; $s2.WindowStyle = 7; $s2.Save(); Write-Host '[OK] 2 raccourcis crees sur le Bureau.' }" 2>nul

echo.
echo ========================================
echo   Installation terminee !
echo ========================================
echo.
echo Pour lancer NotaireAI :
echo   - Double-clique sur "NotaireAI" sur ton Bureau
echo   - (ou sur run.bat dans ce dossier)
echo.
echo Pour l arreter :
echo   - Double-clique sur "Arreter NotaireAI" sur ton Bureau
echo.
pause
