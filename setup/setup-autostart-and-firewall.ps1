# Configura arranque automático silencioso de SlickHub (LAN :8765),
# abre los puertos 8765 (frontal) y 8080 (Basalt-Ada) SOLO en red Privada
# y crea una tarea programada elevada solo para aplicar el Power Limit de la GPU.
# Ejecutar en PowerShell como Administrador.
# Uso opcional: .\setup\setup-autostart-and-firewall.ps1 -GpuPowerLimitW 200  (0 = no crear tarea)

param(
    [int]$GpuPowerLimitW = 200
)

$ErrorActionPreference = "Stop"

$hubDir = Split-Path -Parent $PSScriptRoot
$aiRoot = if (Test-Path "D:\") { "D:\AI" } else { Join-Path $HOME "AI" }

# 1) Acceso directo en carpeta de Inicio de Windows (arranca el icono systray sin ventana CMD visible)
$startupDir = [Environment]::GetFolderPath("Startup")
$oldVbs    = Join-Path $startupDir "LocalAIHub-LAN.vbs"
if (Test-Path $oldVbs) { Remove-Item $oldVbs -Force -ErrorAction SilentlyContinue }
$vbsTarget  = Join-Path $startupDir "SlickHub-LAN.vbs"
$trayScript = Join-Path $PSScriptRoot "start-tray.ps1"
$hubVbsContent = @"
Set sh = CreateObject("WScript.Shell")
sh.Run "powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File ""$trayScript""", 0, False
"@
Set-Content -Path $vbsTarget -Value $hubVbsContent -Encoding ASCII
Write-Host "[OK] SlickHub (systray) añadido al inicio de Windows: $vbsTarget" -ForegroundColor Green

# 2) Opcional: añadir Basalt-Ada en modo lazy si está instalado y tiene un modelo .basalt descargado
$basaltDir = Join-Path $aiRoot "basalt-ada\basalt-v0.11.0-ada.3-windows-x64"
$basaltCfg = Join-Path $basaltDir "basalt_config_lan.json"
if ((Test-Path (Join-Path $basaltDir "bin\basalt.exe")) -and (Test-Path $basaltCfg)) {
    $basaltVbs = Join-Path $startupDir "BasaltAda-LAN-Lazy.vbs"
    $content = @"
Set sh = CreateObject("WScript.Shell")
sh.Run "cmd /c cd /d ""$basaltDir"" && .\bin\basalt.exe serve --config basalt_config_lan.json", 0, False
"@
    Set-Content -Path $basaltVbs -Value $content -Encoding ASCII
    Write-Host "[OK] Basalt-Ada (modo lazy) añadido al inicio de Windows: $basaltVbs" -ForegroundColor Green
} else {
    Write-Host "[INFO] Basalt-Ada aún no añadido al inicio (no detectado en $basaltDir)." -ForegroundColor Yellow
}

# 3) Reglas de Firewall (solo red Privada)
$isAdmin = ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if ($isAdmin) {
    $lanPorts = @(
        @{ Name = "SlickHub LAN"; Port = 8765 },
        @{ Name = "Basalt-Ada LAN";       Port = 8080 },
        @{ Name = "llama-server LAN";     Port = 8081 },
        @{ Name = "MLX LM LAN";           Port = 8082 },
        @{ Name = "Basalt-Ampere LAN";    Port = 8083 },
        @{ Name = "MLX VLM LAN";          Port = 8084 },
        @{ Name = "Strata LAN";           Port = 8085 },
        @{ Name = "Wizza Engine LAN";     Port = 8090 },
        @{ Name = "QEngine LAN";          Port = 8004 },
        @{ Name = "Unsloth LAN";          Port = 8888 },
        @{ Name = "Ollama LAN";           Port = 11434 }
    )
    foreach ($rule in $lanPorts) {
        if (-not (Get-NetFirewallRule -DisplayName $rule.Name -ErrorAction SilentlyContinue)) {
            New-NetFirewallRule -DisplayName $rule.Name -Direction Inbound -Protocol TCP -LocalPort $rule.Port -Action Allow -Profile Private | Out-Null
        }
    }
    Write-Host "[OK] Firewall abierto para todos los motores en red Privada." -ForegroundColor Green

    # 4) Tarea programada elevada SOLO para fijar el Power Limit de la GPU al iniciar sesión
    if ($GpuPowerLimitW -gt 0) {
        $nvidiaSmi = (Get-Command nvidia-smi -ErrorAction SilentlyContinue).Source
        if ($nvidiaSmi) {
            $taskName = "LocalAIHub-GpuPowerLimit"
            $action = New-ScheduledTaskAction -Execute $nvidiaSmi -Argument "-pl $GpuPowerLimitW"
            $trigger = New-ScheduledTaskTrigger -AtLogOn
            $principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Highest
            $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
            Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
            Write-Host "[OK] Tarea programada '$taskName' creada (nvidia-smi -pl $GpuPowerLimitW al iniciar sesión, sin elevar Local AI Hub)." -ForegroundColor Green
        } else {
            Write-Host "[INFO] nvidia-smi no encontrado; se omite la tarea de Power Limit." -ForegroundColor Yellow
        }
    } else {
        Write-Host "[INFO] GpuPowerLimitW=0; se omite la tarea de Power Limit." -ForegroundColor Yellow
    }
} else {
    Write-Host "[AVISO] No ejecutado como Administrador: omite reglas de Firewall y tarea de Power Limit." -ForegroundColor Yellow
    Write-Host "        Vuelve a lanzarlo con 'Ejecutar como Administrador' para abrir 8765/8080 en LAN y configurar nvidia-smi -pl." -ForegroundColor Yellow
}
