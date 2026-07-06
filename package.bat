@echo off
chcp 65001 >nul
title NotaireAI - Packager pour envoi
cd /d %~dp0

echo.
echo ========================================
echo   Creation du ZIP de demonstration
echo ========================================
echo.

REM Verifier que .env.share contient bien une cle (pas le placeholder)
findstr /C:"REMPLACER_PAR_LA_CLE_DE_MARTIN" .env.share >nul
if not errorlevel 1 (
    echo [!] ATTENTION : .env.share contient encore le placeholder.
    echo     Edite C:\dev\notaire-ai\.env.share et remplace
    echo     REMPLACER_PAR_LA_CLE_DE_MARTIN par ta vraie cle Anthropic.
    echo.
    pause
    exit /b 1
)

if exist notaire-ai-demo.zip del notaire-ai-demo.zip

REM Liste des elements a exclure :
REM   .venv          : environnement local Python, elle le recreera
REM   .env           : ton fichier perso avec tes vrais creds
REM   data\*.db      : base SQLite avec tes donnees de test
REM   __pycache__    : caches Python
REM   *.pyc          : compiles Python
REM   .git           : depot git si present
REM   client_secret.json : credentials Google Cloud (tres sensibles)
REM   notaire-ai-demo.zip : ZIP precedent

echo Compression en cours...

powershell -NoProfile -Command "& { ^
    $exclude = @('.venv','.env','*.db','__pycache__','*.pyc','.git','client_secret.json','notaire-ai-demo.zip','.idea','.vscode','PACKAGE_FOR_FRIEND.md'); ^
    $items = Get-ChildItem -Path . -Force | Where-Object { ^
        $name = $_.Name; ^
        -not ($exclude | Where-Object { $name -like $_ }) ^
    }; ^
    $temp = Join-Path $env:TEMP ('notaire-ai-pkg-' + [System.IO.Path]::GetRandomFileName()); ^
    New-Item -ItemType Directory -Path $temp -Force | Out-Null; ^
    foreach ($i in $items) { ^
        Copy-Item -Path $i.FullName -Destination (Join-Path $temp $i.Name) -Recurse -Force; ^
    } ^
    Get-ChildItem -Path $temp -Recurse -Force -Include '__pycache__','*.pyc','*.db' | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue; ^
    Compress-Archive -Path (Join-Path $temp '*') -DestinationPath 'notaire-ai-demo.zip' -Force; ^
    Remove-Item -Path $temp -Recurse -Force; ^
}"

if not exist notaire-ai-demo.zip (
    echo.
    echo [!] Echec de creation du ZIP.
    pause
    exit /b 1
)

REM Afficher la taille
for %%F in (notaire-ai-demo.zip) do set SIZE=%%~zF
set /a SIZEKB=%SIZE% / 1024

echo.
echo ========================================
echo   ZIP cree avec succes !
echo ========================================
echo.
echo Fichier : notaire-ai-demo.zip ^(%SIZEKB% Ko^)
echo Emplacement : %cd%\notaire-ai-demo.zip
echo.
echo Prochaine etape :
echo   1. Envoie ce ZIP a ton amie (WeTransfer, mail, Drive...)
echo   2. Envoie-lui aussi le fichier QUICKSTART.md comme mode d'emploi
echo   3. Quand elle a fini ses tests : va sur console.anthropic.com
echo      et revoque la cle dediee que tu lui as pretee.
echo.
pause
