# Lancement NotaireAI sous PowerShell
# Usage : .\run.ps1
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

if (-Not (Test-Path .venv)) {
    Write-Host "Création de l'environnement virtuel..." -ForegroundColor Cyan
    python -m venv .venv
}

& .\.venv\Scripts\Activate.ps1
pip install -q -r requirements.txt

Write-Host ""
Write-Host "NotaireAI disponible sur http://localhost:8765" -ForegroundColor Green
Write-Host "(le .env est chargé automatiquement par python-dotenv)"
Write-Host ""

uvicorn backend.main:app --reload --port 8765
