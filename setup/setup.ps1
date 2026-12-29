# Local AI Hub — Setup por pasos para Windows (PowerShell + winget)
# Uso: .\setup\setup.ps1

$ErrorActionPreference = "Stop"
Set-Location (Split-Path -Parent $PSScriptRoot)

Write-Host "==========================================" -ForegroundColor Cyan
Write-Host "  Local AI Hub — Setup (Windows / winget)" -ForegroundColor Cyan
Write-Host "==========================================" -ForegroundColor Cyan

function Step([int]$n, [string]$msg) {
    Write-Host ""
    Write-Host "[$n/6] $msg" -ForegroundColor Cyan
    Write-Host "------------------------------------------" -ForegroundColor DarkGray
}

function Refresh-SessionPath {
    $machine = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $user    = [Environment]::GetEnvironmentVariable("Path", "User")
    $env:Path = "$user;$machine;$HOME\.local\bin;$HOME\.cargo\bin;$env:LOCALAPPDATA\Microsoft\WinGet\Links"
}

function Install-WingetPkg([string]$id, [string]$label) {
    try {
        winget install --id $id -e --accept-source-agreements --accept-package-agreements
    } catch {
        Write-Host "[AVISO] No se pudo instalar $label ($id) o ya está instalado." -ForegroundColor Yellow
    }
}

# Paso 1: Comprobar winget
Step 1 "Comprobando winget..."
if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
    Write-Host "[ERROR] No se encontró winget." -ForegroundColor Red
    Write-Host "        Instala 'App Installer' desde Microsoft Store y vuelve a ejecutar .\setup\setup.ps1" -ForegroundColor Yellow
    exit 1
}
Write-Host "[OK] winget detectado." -ForegroundColor Green

# Paso 2: Instalar uv
Step 2 "Comprobando / instalando uv (Python & venv)..."
if (Get-Command uv -ErrorAction SilentlyContinue) {
    Write-Host "[OK] uv ya está instalado." -ForegroundColor Green
} else {
    Write-Host "Instalando astral-sh.uv con winget..."
    Install-WingetPkg "astral-sh.uv" "uv"
    Refresh-SessionPath
}

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "[AVISO] 'uv' se instaló pero aún no está en el PATH de esta ventana." -ForegroundColor Yellow
    Write-Host "        Cierra y abre una PowerShell nueva, y vuelve a ejecutar .\setup\setup.ps1" -ForegroundColor Yellow
    exit 1
}

# Paso 3: Instalar Git
Step 3 "Comprobando / instalando Git..."
if (Get-Command git -ErrorAction SilentlyContinue) {
    Write-Host "[OK] Git ya está instalado." -ForegroundColor Green
} else {
    Install-WingetPkg "Git.Git" "Git"
    Refresh-SessionPath
}

# Paso 4: Instalar 7-Zip (opcional para Wizza Engine)
Step 4 "Comprobando / instalando 7-Zip (opcional para Wizza)..."
if ((Get-Command 7z -ErrorAction SilentlyContinue) -or (Test-Path "C:\Program Files\7-Zip\7z.exe")) {
    Write-Host "[OK] 7-Zip ya está instalado." -ForegroundColor Green
} else {
    Install-WingetPkg "7zip.7zip" "7-Zip"
}

# Paso 5: Elegir almacenamiento (.env + config.json) y dependencias Python
Step 5 "Configurando rutas de almacenamiento (.env / config.json) y uv sync..."
$defaultRoot = Join-Path $HOME "AI"
if (Test-Path ".env") {
    Write-Host "[OK] .env ya existe (no se sobrescribe)." -ForegroundColor Green
} else {
    $chosenRoot = Read-Host "Carpeta base para motores y modelos [$defaultRoot]"
    if ([string]::IsNullOrWhiteSpace($chosenRoot)) { $chosenRoot = $defaultRoot }
    $chosenRoot = $chosenRoot.Trim().TrimEnd('\', '/')
    $chosenModels = Join-Path $chosenRoot "models"
    $envLines = @(
        "HUB_ENGINES_DIR=$chosenRoot",
        "HUB_DOWNLOAD_DIR=$chosenModels"
    )
    Set-Content -Path ".env" -Value $envLines -Encoding UTF8
    New-Item -ItemType Directory -Force -Path $chosenRoot, $chosenModels | Out-Null
    Write-Host "[OK] Creado .env (motores: $chosenRoot · modelos: $chosenModels)" -ForegroundColor Green
}

if (-not (Test-Path "config\config.json")) {
    New-Item -ItemType Directory -Force -Path "config" | Out-Null
    if (Test-Path "config\config.example.json") {
        Copy-Item "config\config.example.json" "config\config.json"
        if (Test-Path ".env") {
            $envMap = @{}
            Get-Content ".env" | ForEach-Object {
                if ($_ -match '^\s*([A-Z0-9_]+)\s*=\s*(.+?)\s*$') { $envMap[$matches[1]] = $matches[2] }
            }
            $cfg = Get-Content "config\config.json" -Raw | ConvertFrom-Json
            if ($envMap.ContainsKey("HUB_ENGINES_DIR")) { $cfg.engines_dir = $envMap["HUB_ENGINES_DIR"] }
            if ($envMap.ContainsKey("HUB_DOWNLOAD_DIR")) {
                $dl = $envMap["HUB_DOWNLOAD_DIR"]
                $cfg.download_dir = $dl
                $paths = @($dl)
                if ($envMap.ContainsKey("HUB_ENGINES_DIR")) { $paths += $envMap["HUB_ENGINES_DIR"] }
                foreach ($old in @("$HOME\.ollama\models", "$HOME\.cache\huggingface\hub", "$HOME\.lmstudio\models", "$HOME\.unsloth")) {
                    if ($paths -notcontains $old) { $paths += $old }
                }
                $cfg.scan_paths = $paths
            }
            $cfg | ConvertTo-Json -Depth 10 | Set-Content "config\config.json" -Encoding UTF8
        }
        Write-Host "[OK] Creado config\config.json con tus rutas." -ForegroundColor Green
    } else {
        Write-Host "[AVISO] No se encontró config\config.example.json; se usará la configuración por defecto / .env." -ForegroundColor Yellow
    }
} else {
    Write-Host "[OK] config\config.json ya existe (no se sobrescribe)." -ForegroundColor Green
}

uv sync
if ($LASTEXITCODE -ne 0) {
    Write-Host "[ERROR] 'uv sync' falló (código $LASTEXITCODE)." -ForegroundColor Red
    exit $LASTEXITCODE
}

# Paso 6: Resumen final
Step 6 "Listo para arrancar Local AI Hub"
Write-Host "[OK] Instalación completada." -ForegroundColor Green
Write-Host ""
Write-Host "Siguientes pasos:"
Write-Host "  1. Arrancar en local:      .\setup\start.cmd"
Write-Host "  2. Arrancar en LAN:        .\setup\start-lan.cmd"
Write-Host "  3. Abrir en el navegador:  http://127.0.0.1:8765"
Write-Host "  4. (Opcional) Autoinicio + Firewall (PowerShell Admin):"
Write-Host "     .\setup\setup-autostart-and-firewall.ps1"
Write-Host ""
Write-Host "Tip: Abre la pestaña 'First Steps' para comprobar GPU, disco, motor y modelos." -ForegroundColor Gray
