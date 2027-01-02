# Rebuild and replace only SlickHub's Python sidecar. Wizza is never stopped.
[CmdletBinding()]
param(
    [string]$RepoRoot = '',
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA 'SlickHub'),
    [int]$Port = 8765,
    [switch]$BuildOnly,
    [switch]$StartIfStopped
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
if ([string]::IsNullOrWhiteSpace($RepoRoot)) {
    $RepoRoot = Split-Path -Parent $PSScriptRoot
}

function Start-DetachedSidecar([string]$Executable, [string]$WorkingDir) {
    # Start-Process children are killed with a Windows OpenSSH session's job.
    # WMI starts an independent process; pass the caller's environment explicitly.
    $environment = @(Get-ChildItem Env: | ForEach-Object { "$($_.Name)=$($_.Value)" })
    if (-not $env:HUB_DATA_DIR) { $environment += 'HUB_DATA_DIR=' + (Join-Path $env:APPDATA 'SlickHub') }
    $startup = New-CimInstance -ClassName Win32_ProcessStartup -Namespace root/cimv2 -ClientOnly -Property @{
        ShowWindow = [uint16]0
        EnvironmentVariables = [string[]]$environment
    }
    $created = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
        CommandLine = ('"' + $Executable + '" --headless')
        CurrentDirectory = $WorkingDir
        ProcessStartupInformation = $startup
    }
    if ($created.ReturnValue -ne 0) { throw "Could not start detached SlickHub sidecar (Windows code $($created.ReturnValue))." }
    return $created.ProcessId
}

$RepoRoot = (Resolve-Path $RepoRoot).Path
$wizzaBefore = @(Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.ProcessName -like 'wizza*' } | Select-Object -ExpandProperty Id)
Push-Location $RepoRoot
try {
    & uv sync
    if ($LASTEXITCODE -ne 0) { throw 'uv sync failed; the installed server was not changed.' }
    New-Item -ItemType Directory -Force 'src-tauri/binaries' | Out-Null
    # Keep these PyInstaller arguments aligned with .github/workflows/release.yml.
    & uv run --with pyinstaller pyinstaller `
        --onefile --noconsole `
        --name 'slickhub-server-x86_64-pc-windows-msvc' `
        --distpath src-tauri/binaries `
        --workpath build/pyinstaller `
        --specpath build `
        --add-data "$RepoRoot/static;static" `
        --hidden-import server `
        --hidden-import uvicorn.logging `
        --hidden-import uvicorn.loops.auto `
        --hidden-import uvicorn.protocols.http.auto `
        --hidden-import uvicorn.protocols.websockets.auto `
        --hidden-import uvicorn.lifespan.on `
        run_server.py
    if ($LASTEXITCODE -ne 0) { throw 'PyInstaller failed; the installed server was not changed.' }
    New-Item -ItemType Directory -Force 'dist' | Out-Null
    $built = Join-Path $RepoRoot 'dist/slickhub-server.exe'
    Copy-Item 'src-tauri/binaries/slickhub-server-x86_64-pc-windows-msvc.exe' $built -Force
    if ($BuildOnly) { Write-Output "Built $built"; return }

    $installed = Join-Path ([IO.Path]::GetFullPath($InstallDir)) 'slickhub-server.exe'
    if (-not (Test-Path $installed)) { throw "Installed sidecar not found at $installed; refusing to stop any process." }
    $backup = "$installed.previous"
    $staged = "$installed.next"
    Copy-Item $built $staged -Force
    Copy-Item $installed $backup -Force
    # Match the executable's full path, not a port, a Python process, or an engine name.
    $sidecars = @(Get-CimInstance Win32_Process | Where-Object {
        $_.Name -eq 'slickhub-server.exe' -and $_.ExecutablePath -and
        [string]::Equals($_.ExecutablePath, $installed, [StringComparison]::OrdinalIgnoreCase)
    })
    if ($sidecars.Count -eq 0) {
        if (-not $StartIfStopped) { throw 'The installed sidecar is stopped; use -StartIfStopped to install and start it without stopping any process.' }
        $listeners = @(Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue)
        if ($listeners.Count -gt 0) { throw 'The configured port belongs to another process; refusing to replace or stop it.' }
    }
    foreach ($process in $sidecars) { Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Seconds 2
    try {
        Move-Item $staged $installed -Force
        Start-DetachedSidecar $installed $InstallDir | Out-Null
        $mode = $null
        for ($i = 0; $i -lt 45; $i++) {
            Start-Sleep -Seconds 1
            try { $mode = Invoke-RestMethod "http://127.0.0.1:$Port/api/swarm/mode" -TimeoutSec 2; break } catch { }
        }
        if (-not $mode -or -not $mode.ok) { throw 'The replacement sidecar failed its /api/swarm/mode health check.' }
        foreach ($id in $wizzaBefore) {
            if (-not (Get-Process -Id $id -ErrorAction SilentlyContinue)) { throw "Wizza PID $id is no longer present; investigate without restarting it." }
        }
        Write-Output 'SlickHub hot-swap passed; Wizza PIDs are unchanged.'
        $mode | Select-Object ok,swarm_mode,branch_mode,hub_status | ConvertTo-Json
        Remove-Item $backup -Force
    } catch {
        $failure = $_
        Get-CimInstance Win32_Process | Where-Object {
            $_.Name -eq 'slickhub-server.exe' -and $_.ExecutablePath -and
            [string]::Equals($_.ExecutablePath, $installed, [StringComparison]::OrdinalIgnoreCase)
        } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
        Start-Sleep -Seconds 1
        Copy-Item $backup $installed -Force
        Start-DetachedSidecar $installed $InstallDir | Out-Null
        throw "Hot-swap failed; previous sidecar restored. $failure"
    } finally {
        if (Test-Path $staged) { Remove-Item $staged -Force }
    }
} finally { Pop-Location }
