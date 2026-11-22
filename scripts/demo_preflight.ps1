[CmdletBinding()]
param(
    [switch]$SkipTests
)

$ErrorActionPreference = "Stop"

function Write-Check([string]$Message) { Write-Host "[CHECK] $Message" -ForegroundColor Cyan }
function Write-Ok([string]$Message) { Write-Host "[ OK  ] $Message" -ForegroundColor Green }
function Stop-Check([string]$Message) { throw "[BLOCKED] $Message" }

Write-Host "MarketShift-SuperBot — Windows DEMO preflight (read-only)" -ForegroundColor White
Write-Host "This script does NOT connect to MT5, authenticate to a broker, or send orders."

if ($env:OS -ne "Windows_NT") { Stop-Check "Ce script doit être exécuté sous Windows." }
Write-Ok "Windows détecté."

$python = Get-Command python -ErrorAction SilentlyContinue
if (-not $python) { Stop-Check "Python introuvable dans PATH. Installer Python 3.11 et rouvrir PowerShell." }
$pythonVersion = & python -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')"
if ($LASTEXITCODE -ne 0 -or $pythonVersion -notmatch '^3\.11\.') {
    Stop-Check "Python 3.11 requis; version détectée: $pythonVersion"
}
Write-Ok "Python $pythonVersion détecté."

$git = Get-Command git -ErrorAction SilentlyContinue
if (-not $git) { Stop-Check "Git introuvable dans PATH." }
$repoRoot = (& git rev-parse --show-toplevel 2>$null)
if ($LASTEXITCODE -ne 0 -or -not $repoRoot) { Stop-Check "Le répertoire courant n'est pas un checkout Git." }
Set-Location $repoRoot
$branch = (& git branch --show-current).Trim()
$head = (& git rev-parse HEAD).Trim()
Write-Ok "Dépôt Git détecté — branche: $branch — HEAD: $head"

$envFile = Join-Path $repoRoot ".env"
if (-not (Test-Path $envFile)) { Stop-Check "Fichier .env absent. Le créer localement à partir du runbook, sans publier ses secrets." }
$ignoreResult = & git check-ignore -q .env 2>$null
if ($LASTEXITCODE -ne 0) { Stop-Check ".env n'est pas ignoré par Git. Ne pas poursuivre avant correction de .gitignore." }
Write-Ok ".env présent et ignoré par Git."

$settings = @{}
Get-Content $envFile | ForEach-Object {
    $line = $_.Trim()
    if ($line -and -not $line.StartsWith("#") -and $line.Contains("=")) {
        $parts = $line.Split("=", 2)
        $settings[$parts[0].Trim()] = $parts[1].Trim().Trim('"').Trim("'")
    }
}
if ($settings["BROKER_MODE"] -ne "local_mt5") { Stop-Check "BROKER_MODE doit être local_mt5 pour le premier pilote Windows MT5." }
if ($settings["ENVIRONMENT"] -notin @("staging", "production", "prod")) { Stop-Check "ENVIRONMENT doit être staging pour la préparation contrôlée." }
if ($settings["DEMO_TRADING_ENABLED"] -ne "false") { Stop-Check "DEMO_TRADING_ENABLED doit rester false pendant le preflight." }
if ([string]::IsNullOrWhiteSpace($settings["API_SECRET_KEY"]) -or $settings["API_SECRET_KEY"].Length -lt 32) {
    Stop-Check "API_SECRET_KEY absente ou trop courte (minimum 32 caractères). Sa valeur n'est jamais affichée."
}
$activeBroker = if ([string]::IsNullOrWhiteSpace($settings["ACTIVE_BROKER"])) { "xm" } else { $settings["ACTIVE_BROKER"].ToLowerInvariant() }
$credentialKeys = switch ($activeBroker) {
    "xm" { @("XM_LOGIN", "XM_PASSWORD", "XM_SERVER") }
    "exness" { @("EXNESS_LOGIN", "EXNESS_PASSWORD", "EXNESS_SERVER") }
    default { Stop-Check "ACTIVE_BROKER '$activeBroker' non pris en charge par ce preflight." }
}
foreach ($key in $credentialKeys) {
    if ([string]::IsNullOrWhiteSpace($settings[$key])) { Stop-Check "Paramètre $key manquant dans .env." }
}
$apiSecret = $settings["API_SECRET_KEY"]
if ($apiSecret -match '(?i)placeholder|changeme|your_api|password|secret
Write-Check "Vérification des modules Python — sans initialisation MT5."
& python -c "import MetaTrader5, fastapi, sqlalchemy, pytest; print('Dépendances principales importables')"
if ($LASTEXITCODE -ne 0) { Stop-Check "Dépendances manquantes. Installer requirements.txt dans l'environnement virtuel." }
Write-Ok "Dépendances principales importables."

$terminal = Get-Process -Name "terminal64" -ErrorAction SilentlyContinue
if ($terminal) { Write-Ok "Processus terminal64 détecté (aucune connexion effectuée)." }
else { Write-Host "[INFO ] terminal64 non détecté. Cela n'empêche pas le preflight; aucune connexion n'est tentée." -ForegroundColor Yellow }

if (-not $SkipTests) {
    Write-Check "Lint de sécurité Ruff."
    & python -m ruff check . --select=E9,F63,F7,F82
    if ($LASTEXITCODE -ne 0) { Stop-Check "Ruff a échoué." }
    Write-Ok "Ruff réussi."

    Write-Check "Tests automatisés."
    & python -m pytest tests/ -q
    if ($LASTEXITCODE -ne 0) { Stop-Check "Pytest a échoué." }
    Write-Ok "Pytest réussi."
}

Write-Host ""
Write-Host "PREFLIGHT OK — aucun accès broker, aucune activation d'ordre, aucun ordre envoyé." -ForegroundColor Green
Write-Host "DEMO_TRADING_ENABLED reste false. La connexion MT5 et tout ordre démo exigent une autorisation distincte."
) {
    Stop-Check "API_SECRET_KEY semble être une valeur placeholder."
}
Write-Ok "Configuration DEMO de préparation valide pour $activeBroker (aucun secret affiché)."

Write-Check "Vérification des modules Python — sans initialisation MT5."
& python -c "import MetaTrader5, fastapi, sqlalchemy, pytest; print('Dépendances principales importables')"
if ($LASTEXITCODE -ne 0) { Stop-Check "Dépendances manquantes. Installer requirements.txt dans l'environnement virtuel." }
Write-Ok "Dépendances principales importables."

$terminal = Get-Process -Name "terminal64" -ErrorAction SilentlyContinue
if ($terminal) { Write-Ok "Processus terminal64 détecté (aucune connexion effectuée)." }
else { Write-Host "[INFO ] terminal64 non détecté. Cela n'empêche pas le preflight; aucune connexion n'est tentée." -ForegroundColor Yellow }

if (-not $SkipTests) {
    Write-Check "Lint de sécurité Ruff."
    & python -m ruff check . --select=E9,F63,F7,F82
    if ($LASTEXITCODE -ne 0) { Stop-Check "Ruff a échoué." }
    Write-Ok "Ruff réussi."

    Write-Check "Tests automatisés."
    & python -m pytest tests/ -q
    if ($LASTEXITCODE -ne 0) { Stop-Check "Pytest a échoué." }
    Write-Ok "Pytest réussi."
}

Write-Host ""
Write-Host "PREFLIGHT OK — aucun accès broker, aucune activation d'ordre, aucun ordre envoyé." -ForegroundColor Green
Write-Host "DEMO_TRADING_ENABLED reste false. La connexion MT5 et tout ordre démo exigent une autorisation distincte."
