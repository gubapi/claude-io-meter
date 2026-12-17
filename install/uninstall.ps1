<#
.SYNOPSIS
    Removes Claude I/O Meter for the current Windows user.

.DESCRIPTION
    Normally run from Settings > Apps > Installed apps > Claude I/O Meter > Uninstall.
    It can also be run by hand:

        powershell -ExecutionPolicy Bypass -File "$env:LOCALAPPDATA\Programs\claude-io-meter\uninstall.ps1"

    It stops the server, removes the autostart entry, the Start menu shortcut and
    the Apps entry, and takes its settings back out of every Claude Code profile
    it wired. Your previous status line and any env values it replaced are restored.
    It asks whether to keep your usage history for a later reinstall.

.PARAMETER Quiet
    No prompts. Keeps the usage history unless -PurgeData is given.

.PARAMETER PurgeData
    Also delete the usage history and tokens.
#>
param(
    [switch]$Quiet,
    [switch]$PurgeData
)

$ErrorActionPreference = 'Continue'
$Root      = Join-Path $env:LOCALAPPDATA 'Programs\claude-io-meter'
$AppDir    = Join-Path $Root 'app'
$DataDir   = Join-Path $Root 'data'
$RunKey    = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$UninstKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\claude-io-meter'
$Shortcut  = Join-Path ([Environment]::GetFolderPath('Programs')) 'Claude IO Meter.url'

Set-Location $env:TEMP   # never hold the install folder open

function Say($msg, $color = 'Gray') { if (-not $Quiet) { Write-Host $msg -ForegroundColor $color } }

function Read-JsonFile($path) {
    if (-not (Test-Path -LiteralPath $path)) { return $null }
    $raw = [IO.File]::ReadAllText($path)
    if ([string]::IsNullOrWhiteSpace($raw)) { return $null }
    return ($raw | ConvertFrom-Json)
}

function Get-Prop($obj, $name) {
    if ($null -ne $obj -and $obj.PSObject.Properties[$name]) { return $obj.$name }
    return $null
}

function Set-Prop($obj, $name, $value) {
    if ($obj.PSObject.Properties[$name]) { $obj.$name = $value }
    else { $obj | Add-Member -NotePropertyName $name -NotePropertyValue $value }
}

# ---------------------------------------------------------------- keep history?
$keepData = -not $PurgeData
if (-not $Quiet -and -not $PurgeData -and (Test-Path -LiteralPath (Join-Path $DataDir 'iometer.db'))) {
    try {
        Add-Type -AssemblyName System.Windows.Forms
        $answer = [System.Windows.Forms.MessageBox]::Show(
            "Keep your Claude I/O Meter usage history?`n`nYes keeps it for a future reinstall.`nNo deletes it along with the app.",
            'Uninstall Claude I/O Meter',
            [System.Windows.Forms.MessageBoxButtons]::YesNo,
            [System.Windows.Forms.MessageBoxIcon]::Question)
        $keepData = ($answer -eq [System.Windows.Forms.DialogResult]::Yes)
    } catch { $keepData = $true }
}

Say ""
Say "  Removing Claude I/O Meter" 'White'

# ---------------------------------------------------------------- stop server
$procs = Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -and $_.CommandLine -like "*$AppDir*server.py*" }
foreach ($p in $procs) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }
Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -and $_.CommandLine -like "*$AppDir*tray.ps1*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
if ($procs) { Start-Sleep -Milliseconds 800; Say "    stopped the server" 'DarkGray' }

Remove-ItemProperty -Path $RunKey -Name 'ClaudeIoMeter' -ErrorAction SilentlyContinue
Say "    removed autostart" 'DarkGray'

# ---------------------------------------------------------------- Claude Code profiles
# connect.py knows exactly what it changed (settings, launchers, PATH); let it undo that first
$py = Join-Path $Root 'python\python.exe'
$connectPy = Join-Path $AppDir 'connect.py'
if ((Test-Path -LiteralPath $py) -and (Test-Path -LiteralPath $connectPy)) {
    $out = & $py $connectPy --data-dir $DataDir unwire --all 2>&1
    if ($LASTEXITCODE -eq 0) { Say "    disconnected Claude Code profiles" 'DarkGray' }
    else { Say "    ! $out" 'Yellow' }
}

# fallback for anything left (e.g. Python already gone)
$profiles = @()
$loaded = $null
try { $loaded = Read-JsonFile (Join-Path $DataDir 'profiles.json') } catch { }
if ($loaded) { $profiles = @($loaded) }

foreach ($pr in $profiles) {
    $path = Get-Prop $pr 'settingsPath'
    if (-not $path -or -not (Test-Path -LiteralPath $path)) { continue }
    try {
        $settings = Read-JsonFile $path
        if ($null -eq $settings) { continue }
        $changed = $false

        # status line: only touch it if it is still ours
        $sl = Get-Prop $settings 'statusLine'
        if ($sl -and ("$(Get-Prop $sl 'command')" -like '*claude-io-meter*statusline.py*')) {
            $previous = Get-Prop $pr 'previousStatusLine'
            if ($previous) { $settings.statusLine = $previous }
            else { $settings.PSObject.Properties.Remove('statusLine') }
            $changed = $true
        }

        # env: remove the values we set (if unchanged since), restore what we replaced
        $envObj = Get-Prop $settings 'env'
        $envSet = Get-Prop $pr 'envSet'
        $envPrev = Get-Prop $pr 'envPrevious'
        if ($envObj -and $envSet) {
            foreach ($prop in $envSet.PSObject.Properties) {
                $k = $prop.Name
                if ((Get-Prop $envObj $k) -eq $prop.Value) {
                    $old = Get-Prop $envPrev $k
                    if ($null -ne $old) { Set-Prop $envObj $k $old }
                    else { $envObj.PSObject.Properties.Remove($k) }
                    $changed = $true
                }
            }
            if (-not (Get-Prop $pr 'hadEnv') -and @($envObj.PSObject.Properties).Count -eq 0) {
                $settings.PSObject.Properties.Remove('env')
            }
        }

        # the io-meter mod: our marketplace entry and the plugin switch
        $mk = Get-Prop $settings 'extraKnownMarketplaces'
        if ($mk -and (Get-Prop $mk 'claude-io-meter')) { $mk.PSObject.Properties.Remove('claude-io-meter'); $changed = $true }
        $ep = Get-Prop $settings 'enabledPlugins'
        if ($ep -and $ep.PSObject.Properties['io-meter@claude-io-meter']) { $ep.PSObject.Properties.Remove('io-meter@claude-io-meter'); $changed = $true }

        if ($changed) {
            $json = $settings | ConvertTo-Json -Depth 32
            [IO.File]::WriteAllText($path, $json, (New-Object Text.UTF8Encoding $false))
            Say "    cleaned $path" 'DarkGray'
        }
    } catch {
        Say "    ! couldn't update $path : $($_.Exception.Message)" 'Yellow'
    }
}

# claude-<account> launchers live in $Root\bin; take that folder off the user PATH
$binDir = Join-Path $Root 'bin'
try {
    $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
    if ($userPath -and ($userPath -split ';' | Where-Object { $_.TrimEnd('\') -eq $binDir })) {
        $keep = $userPath -split ';' | Where-Object { $_ -and $_.TrimEnd('\') -ne $binDir }
        [Environment]::SetEnvironmentVariable('Path', ($keep -join ';'), 'User')
        Say "    removed the claude-<account> commands from PATH" 'DarkGray'
    }
} catch { }

# ---------------------------------------------------------------- shortcut, Apps entry, files
Remove-Item -LiteralPath $Shortcut -Force -ErrorAction SilentlyContinue
Remove-Item -Path $UninstKey -Recurse -Force -ErrorAction SilentlyContinue
Say "    removed Start menu shortcut and Apps entry" 'DarkGray'

Get-ChildItem -LiteralPath $DataDir -Directory -Filter 'iometer-update-*' -ErrorAction SilentlyContinue |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

if (Test-Path -LiteralPath $Root) {
    if ($keepData) {
        Get-ChildItem -LiteralPath $Root -Force | Where-Object { $_.Name -ne 'data' } |
            Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
        Say "    kept your history in $DataDir" 'DarkGray'
    } else {
        Remove-Item -LiteralPath $Root -Recurse -Force -ErrorAction SilentlyContinue
    }
    # anything still locked (e.g. this script, if run from there) goes once we exit
    $leftover = Get-ChildItem -LiteralPath $Root -Force -ErrorAction SilentlyContinue |
        Where-Object { -not ($keepData -and $_.Name -eq 'data') }
    if ($leftover) {
        $target = $(if ($keepData) { $AppDir } else { $Root })
        Start-Process -WindowStyle Hidden -FilePath "$env:SystemRoot\System32\cmd.exe" `
            -ArgumentList "/c ping -n 4 127.0.0.1 >nul & rmdir /s /q `"$target`" & rmdir /s /q `"$Root\python`" & rmdir /s /q `"$Root\bin`" & del /q `"$Root\*.ps1`" & rmdir `"$Root`""
    }
}

Say ""
Say "  Claude I/O Meter has been removed." 'Green'
if ($keepData) { Say "  Usage history kept in $DataDir (reinstall picks it up, or delete the folder)." 'DarkGray' }
Say ""
if (-not $Quiet) { Start-Sleep -Seconds 3 }
