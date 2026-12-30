Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

$HubDir = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$PyExe = Join-Path $HubDir ".venv\Scripts\python.exe"
if (-not (Test-Path $PyExe)) { $PyExe = "python" }
$LogFile = Join-Path $HubDir "hub.log"
$Url = "http://127.0.0.1:8765"

$script:ServerProc = $null

function Stop-HubServer {
    if ($script:ServerProc -and -not $script:ServerProc.HasExited) {
        try { $script:ServerProc.Kill() } catch {}
        try { $script:ServerProc.WaitForExit(2000) | Out-Null } catch {}
    }
    $script:ServerProc = $null
    Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue |
        Select-Object -ExpandProperty OwningProcess -Unique |
        ForEach-Object { Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue }
}

function Start-HubServer {
    Stop-HubServer
    Start-Sleep -Milliseconds 300
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = "cmd.exe"
    $psi.Arguments = "/c `"`"$PyExe`" -m uvicorn server:app --host 0.0.0.0 --port 8765 >> `"$LogFile`" 2>&1`""
    $psi.WorkingDirectory = $HubDir
    $psi.CreateNoWindow = $true
    $psi.UseShellExecute = $false
    $script:ServerProc = [System.Diagnostics.Process]::Start($psi)
}

Start-HubServer

$tray = New-Object System.Windows.Forms.NotifyIcon
$IconPath = Join-Path $HubDir "static\slickhub.ico"
if (Test-Path $IconPath) {
    try { $tray.Icon = New-Object System.Drawing.Icon($IconPath) } catch { $tray.Icon = [System.Drawing.SystemIcons]::Application }
} else {
    $tray.Icon = [System.Drawing.SystemIcons]::Application
}
$tray.Text = "SlickHub (:8765)"
$tray.Visible = $true

$menu = New-Object System.Windows.Forms.ContextMenuStrip

$miOpen = $menu.Items.Add("Open SlickHub")
$miOpen.add_Click({ Start-Process $Url })

$miRestart = $menu.Items.Add("Restart Server")
$miRestart.add_Click({
    Start-HubServer
    $tray.ShowBalloonTip(2000, "SlickHub", "Server restarted on :8765", [System.Windows.Forms.ToolTipIcon]::Info)
})

$miLog = $menu.Items.Add("View Log (hub.log)")
$miLog.add_Click({
    if (Test-Path $LogFile) { Start-Process notepad.exe $LogFile }
})

$menu.Items.Add("-") | Out-Null

$miQuit = $menu.Items.Add("Quit")
$miQuit.add_Click({
    Stop-HubServer
    $tray.Visible = $false
    $tray.Dispose()
    [System.Windows.Forms.Application]::Exit()
})

$tray.ContextMenuStrip = $menu
$tray.add_DoubleClick({ Start-Process $Url })

$tray.ShowBalloonTip(2500, "SlickHub", "Running on http://127.0.0.1:8765", [System.Windows.Forms.ToolTipIcon]::Info)
[System.Windows.Forms.Application]::Run()
