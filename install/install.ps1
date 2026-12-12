<#
.SYNOPSIS
    Installs (or upgrades) Claude I/O Meter for the current Windows user.

.DESCRIPTION
    One line, no admin rights:

        irm https://raw.githubusercontent.com/gubapi/claude-io-meter/main/install/install.ps1 | iex

    What it does, all under your user profile:
      * puts the app and a private copy of Python (embeddable 3.13, SHA-256 checked)
        in %LOCALAPPDATA%\Programs\claude-io-meter
      * creates access tokens in ...\claude-io-meter\data
      * starts the server now and at every sign-in (HKCU Run key)
      * wires one Claude Code profile: status line + OpenTelemetry settings in
        settings.json (the original is backed up first)
      * adds a "Claude IO Meter" Start menu shortcut to the dashboard
      * registers itself under Settings > Apps > Installed apps, so it can be
        uninstalled from there

    Run it again to upgrade, or to wire another Claude Code profile/account:

        & ([scriptblock]::Create((irm https://raw.githubusercontent.com/gubapi/claude-io-meter/main/install/install.ps1))) `
            -Account work -ClaudeConfigDir "$HOME\.claude-work"

    When piping to iex you can't pass parameters, so each one also reads an
    environment variable (IOMETER_ACCOUNT, IOMETER_CLAUDE_DIR, IOMETER_PORT, ...).

.PARAMETER Account
    Label for the Claude Code profile being wired, e.g. "personal" or "work".
    It gets its own token, so its data is always filed under this name.
    Leave empty to let the server use the identity Claude Code reports.

.PARAMETER ClaudeConfigDir
    The Claude Code config folder to wire. Default: $env:CLAUDE_CONFIG_DIR, else ~\.claude

.PARAMETER Port
    Local port for the server. Default 8787.

.PARAMETER NoTelemetryConfig
    Only set up the status line; leave Claude Code's OpenTelemetry settings alone.

.PARAMETER SkipClaudeConfig
    Install and start the server without touching any Claude Code settings.
#>
param(
    [string]$Account = $env:IOMETER_ACCOUNT,
    [string]$ClaudeConfigDir = $env:IOMETER_CLAUDE_DIR,
    [int]$Port = $(if ($env:IOMETER_PORT) { [int]$env:IOMETER_PORT } else { 0 }),
    [string]$Repo = $(if ($env:IOMETER_REPO) { $env:IOMETER_REPO } else { 'gubapi/claude-io-meter' }),
    [string]$Ref = $(if ($env:IOMETER_REF) { $env:IOMETER_REF } else { 'main' }),
    [string]$SourceDir = $env:IOMETER_SOURCE,
    [switch]$NoTelemetryConfig = ($env:IOMETER_NO_TELEMETRY -eq '1'),
    [switch]$SkipClaudeConfig = ($env:IOMETER_SKIP_CLAUDE -eq '1')
)

function Install-ClaudeIoMeter {
    $ErrorActionPreference = 'Stop'
    $ProgressPreference = 'SilentlyContinue'   # Invoke-WebRequest is very slow with the progress bar on 5.1
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

    # ------------------------------------------------------------------ constants
    $AppId       = 'claude-io-meter'
    $DisplayName = 'Claude I/O Meter'
    $Root        = Join-Path $env:LOCALAPPDATA 'Programs\claude-io-meter'
    $AppDir      = Join-Path $Root 'app'
    $DataDir     = Join-Path $Root 'data'
    $PyDir       = Join-Path $Root 'python'
    $RunKey      = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
    $RunValue    = 'ClaudeIoMeter'
    $UninstKey   = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\$AppId"
    $Shortcut    = Join-Path ([Environment]::GetFolderPath('Programs')) 'Claude IO Meter.url'

    $PyVersion = '3.13.17'
    $PyBuilds = @{
        'AMD64' = @{ Url = "https://www.python.org/ftp/python/$PyVersion/python-$PyVersion-embed-amd64.zip"
                     Sha = '9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38' }
        'ARM64' = @{ Url = "https://www.python.org/ftp/python/$PyVersion/python-$PyVersion-embed-arm64.zip"
                     Sha = '7b58787a047b400edbfcb539aa3cdb4e2ed77bf0f22cae42b7c01cedd7dd6614' }
    }

    function Step($n, $msg) { Write-Host ("[{0}] {1}" -f $n, $msg) -ForegroundColor Cyan }
    function Info($msg)     { Write-Host "    $msg" -ForegroundColor DarkGray }
    function Warn($msg)     { Write-Host "    ! $msg" -ForegroundColor Yellow }

    function New-Token {
        $bytes = New-Object byte[] 24
        $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
        $rng.GetBytes($bytes); $rng.Dispose()
        ([Convert]::ToBase64String($bytes)).TrimEnd('=').Replace('+', '-').Replace('/', '_')
    }

    function Write-Utf8NoBom($path, $text) {
        [IO.File]::WriteAllText($path, $text, (New-Object Text.UTF8Encoding $false))
    }

    function Read-JsonFile($path) {
        if (-not (Test-Path -LiteralPath $path)) { return $null }
        $raw = [IO.File]::ReadAllText($path)
        if ([string]::IsNullOrWhiteSpace($raw)) { return $null }
        return ($raw | ConvertFrom-Json)
    }

    function Set-Prop($obj, $name, $value) {
        if ($obj.PSObject.Properties[$name]) { $obj.$name = $value }
        else { $obj | Add-Member -NotePropertyName $name -NotePropertyValue $value }
    }

    function Get-Prop($obj, $name) {
        if ($null -ne $obj -and $obj.PSObject.Properties[$name]) { return $obj.$name }
        return $null
    }

    function Stop-IoMeterServer {
        $procs = Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" -ErrorAction SilentlyContinue |
            Where-Object { $_.CommandLine -and $_.CommandLine -like "*$AppDir*server.py*" }
        foreach ($p in $procs) {
            Info "stopping running server (pid $($p.ProcessId))"
            Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
        }
        if ($procs) { Start-Sleep -Milliseconds 700 }
    }

    function Test-PortFree($p) {
        try {
            $l = New-Object Net.Sockets.TcpListener ([Net.IPAddress]::Loopback), $p
            $l.Start(); $l.Stop(); return $true
        } catch { return $false }
    }

    # Claude Code runs status line commands through Git Bash or PowerShell. Both accept
    # an unquoted first word, so give the exe a path without spaces when we can.
    function Get-CommandPath($path) {
        $fwd = $path.Replace('\', '/')
        if ($fwd -notmatch ' ') { return $fwd }
        try {
            $short = (New-Object -ComObject Scripting.FileSystemObject).GetFile($path).ShortPath
            if ($short -and $short -notmatch ' ') { return $short.Replace('\', '/') }
        } catch { }
        Warn "your profile path has spaces and 8.3 names are off; the status line will need Git Bash"
        return '"' + $fwd + '"'
    }

    # ------------------------------------------------------------------ checks
    if ([Environment]::OSVersion.Platform -ne 'Win32NT') { throw "This installer is for Windows. See the README for macOS/Linux." }
    $arch = $env:PROCESSOR_ARCHITECTURE
    if ($env:PROCESSOR_ARCHITEW6432) { $arch = $env:PROCESSOR_ARCHITEW6432 }
    if (-not $PyBuilds.ContainsKey($arch)) { throw "Unsupported CPU architecture: $arch (need AMD64 or ARM64)." }

    $existing = Test-Path -LiteralPath (Join-Path $AppDir 'server.py')
    Write-Host ""
    Write-Host ("  {0} - {1}" -f $DisplayName, $(if ($existing) { 'upgrade / add profile' } else { 'install' })) -ForegroundColor White
    Write-Host ("  {0}" -f $Root) -ForegroundColor DarkGray
    Write-Host ""

    New-Item -ItemType Directory -Force -Path $Root, $AppDir, $DataDir, (Join-Path $DataDir 'clients') | Out-Null

    # Port: remember the one chosen at first install
    $state = Read-JsonFile (Join-Path $DataDir 'install.json')
    if (-not $Port) { $Port = $(if (Get-Prop $state 'port') { [int](Get-Prop $state 'port') } else { 8787 }) }

    # ------------------------------------------------------------------ 1. app files
    Step 1 "Getting the app ($Repo@$Ref)"
    $tmp = Join-Path $env:TEMP ("claude-io-meter-" + [Guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $tmp | Out-Null
    try {
        if ($SourceDir) {
            $src = (Resolve-Path $SourceDir).Path
            Info "from local folder $src"
        } else {
            $zip = Join-Path $tmp 'src.zip'
            if ($env:GITHUB_TOKEN) {
                Invoke-WebRequest -UseBasicParsing -OutFile $zip -Uri "https://api.github.com/repos/$Repo/zipball/$Ref" `
                    -Headers @{ Authorization = "Bearer $($env:GITHUB_TOKEN)"; 'User-Agent' = 'claude-io-meter-installer' }
            } else {
                Invoke-WebRequest -UseBasicParsing -OutFile $zip -Uri "https://github.com/$Repo/archive/$Ref.zip"
            }
            Expand-Archive -LiteralPath $zip -DestinationPath (Join-Path $tmp 'x') -Force
            $src = (Get-ChildItem -LiteralPath (Join-Path $tmp 'x') -Directory | Select-Object -First 1).FullName
        }
        foreach ($f in 'app\server.py', 'app\statusline.py', 'app\dashboard.html', 'app\VERSION', 'install\uninstall.ps1') {
            if (-not (Test-Path -LiteralPath (Join-Path $src $f))) { throw "Source is missing $f" }
        }
        Stop-IoMeterServer
        Copy-Item -Path (Join-Path $src 'app\*') -Destination $AppDir -Recurse -Force
        Copy-Item -LiteralPath (Join-Path $src 'install\uninstall.ps1') -Destination (Join-Path $Root 'uninstall.ps1') -Force
        Copy-Item -LiteralPath (Join-Path $src 'install\install.ps1') -Destination (Join-Path $Root 'install.ps1') -Force -ErrorAction SilentlyContinue
        $Version = (Get-Content -LiteralPath (Join-Path $AppDir 'VERSION') -TotalCount 1).Trim()
        Info "version $Version"
    } finally {
        Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
    }

    # ------------------------------------------------------------------ 2. python
    $PyExe  = Join-Path $PyDir 'python.exe'
    $PywExe = Join-Path $PyDir 'pythonw.exe'
    $haveVersion = Get-Prop $state 'python'
    if ((Test-Path -LiteralPath $PywExe) -and $haveVersion -eq "$PyVersion-$arch") {
        Step 2 "Python $PyVersion already in place"
    } else {
        Step 2 "Downloading Python $PyVersion embeddable ($arch, about 11 MB)"
        $b = $PyBuilds[$arch]
        $pyZip = Join-Path $env:TEMP "python-$PyVersion-embed-$arch.zip"
        Invoke-WebRequest -UseBasicParsing -OutFile $pyZip -Uri $b.Url
        $hash = (Get-FileHash -LiteralPath $pyZip -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($hash -ne $b.Sha) {
            Remove-Item -LiteralPath $pyZip -Force
            throw "Python download failed its SHA-256 check (got $hash). Nothing was changed; try again later."
        }
        Info "SHA-256 verified"
        if (Test-Path -LiteralPath $PyDir) { Remove-Item -LiteralPath $PyDir -Recurse -Force }
        Expand-Archive -LiteralPath $pyZip -DestinationPath $PyDir -Force
        Remove-Item -LiteralPath $pyZip -Force
    }

    # ------------------------------------------------------------------ 3. tokens
    Step 3 "Setting up access tokens"
    $accountsPath = Join-Path $DataDir 'accounts.json'
    $accounts = Read-JsonFile $accountsPath
    if ($null -eq $accounts) { $accounts = [pscustomobject]@{ tokens = [pscustomobject]@{}; aliases = [pscustomobject]@{} } }
    if ($null -eq (Get-Prop $accounts 'tokens'))  { Set-Prop $accounts 'tokens'  ([pscustomobject]@{}) }
    if ($null -eq (Get-Prop $accounts 'aliases')) { Set-Prop $accounts 'aliases' ([pscustomobject]@{}) }

    $adminToken = $null; $acctToken = $null
    foreach ($p in $accounts.tokens.PSObject.Properties) {
        if ((Get-Prop $p.Value 'admin') -eq $true -and -not $adminToken) { $adminToken = $p.Name }
        if ($Account -and (Get-Prop $p.Value 'account') -eq $Account -and -not $acctToken) { $acctToken = $p.Name }
    }
    if (-not $adminToken) {
        $adminToken = New-Token
        $accounts.tokens | Add-Member -NotePropertyName $adminToken -NotePropertyValue ([pscustomobject]@{ admin = $true; note = 'dashboard (created by installer)' })
        Info "created dashboard token"
    }
    if ($Account -and -not $acctToken) {
        $acctToken = New-Token
        $accounts.tokens | Add-Member -NotePropertyName $acctToken -NotePropertyValue ([pscustomobject]@{ account = $Account })
        Info "created token for account '$Account'"
    }
    Write-Utf8NoBom $accountsPath ($accounts | ConvertTo-Json -Depth 10)

    # ------------------------------------------------------------------ 4. server + autostart
    Step 4 "Starting the server on 127.0.0.1:$Port"
    if (-not (Test-PortFree $Port)) {
        throw "Port $Port is already in use. Re-run with -Port <n> (or `$env:IOMETER_PORT='<n>')."
    }
    $dbPath  = Join-Path $DataDir 'iometer.db'
    $logPath = Join-Path $DataDir 'server.log'
    $serverArgs = @("`"$AppDir\server.py`"", '--port', $Port, '--db', "`"$dbPath`"",
                    '--accounts', "`"$accountsPath`"", '--log', "`"$logPath`"")
    Set-ItemProperty -Path $RunKey -Name $RunValue -Value ("`"$PywExe`" " + ($serverArgs -join ' '))
    Start-Process -FilePath $PywExe -ArgumentList $serverArgs -WindowStyle Hidden -WorkingDirectory $Root
    $ok = $false
    for ($i = 0; $i -lt 30 -and -not $ok; $i++) {
        Start-Sleep -Milliseconds 300
        try {   # WebClient with no proxy, so a corporate proxy setting can't swallow localhost
            $wc = New-Object Net.WebClient; $wc.Proxy = $null
            $ok = ($wc.DownloadString("http://127.0.0.1:$Port/healthz") -match '"ok"')
            $wc.Dispose()
        } catch { }
    }
    if ($ok) { Info "running; starts automatically when you sign in" }
    else { Warn "server didn't answer yet; see $logPath" }

    # ------------------------------------------------------------------ 5. Claude Code profile
    $profilesPath = Join-Path $DataDir 'profiles.json'
    $profiles = @()
    $loaded = Read-JsonFile $profilesPath
    if ($loaded) { $profiles = @($loaded) }

    if ($SkipClaudeConfig) {
        Step 5 "Skipping Claude Code settings (-SkipClaudeConfig)"
    } else {
        if (-not $ClaudeConfigDir) { $ClaudeConfigDir = $(if ($env:CLAUDE_CONFIG_DIR) { $env:CLAUDE_CONFIG_DIR } else { Join-Path $HOME '.claude' }) }
        if ($ClaudeConfigDir.StartsWith('~')) { $ClaudeConfigDir = $HOME + $ClaudeConfigDir.Substring(1) }
        $ClaudeConfigDir = [IO.Path]::GetFullPath($ClaudeConfigDir)
        Step 5 "Wiring Claude Code profile $ClaudeConfigDir$(if ($Account) { " as '$Account'" })"
        New-Item -ItemType Directory -Force -Path $ClaudeConfigDir | Out-Null
        $settingsPath = Join-Path $ClaudeConfigDir 'settings.json'

        $settings = $null
        try { $settings = Read-JsonFile $settingsPath }
        catch { throw "Couldn't parse $settingsPath ($($_.Exception.Message)). Fix it or re-run with -SkipClaudeConfig." }
        if ($null -eq $settings) { $settings = [pscustomobject]@{} }
        $backup = "$settingsPath.before-io-meter"
        if ((Test-Path -LiteralPath $settingsPath) -and -not (Test-Path -LiteralPath $backup)) {
            Copy-Item -LiteralPath $settingsPath -Destination $backup
            Info "backed up settings.json to $(Split-Path $backup -Leaf)"
        }

        $key = $(if ($Account) { $Account } else { 'default' })
        $safeKey = ($key -replace '[^A-Za-z0-9._-]', '_')
        $clientPath = Join-Path $DataDir "clients\$safeKey.json"
        $clientToken = $(if ($acctToken) { $acctToken } else { $adminToken })
        $client = [ordered]@{ url = "http://127.0.0.1:$Port"; token = $clientToken }
        if ($Account) { $client.account = $Account }
        Write-Utf8NoBom $clientPath ($client | ConvertTo-Json)

        $prev = $profiles | Where-Object { $_.claudeDir -eq $ClaudeConfigDir } | Select-Object -First 1
        $record = [pscustomobject]@{
            claudeDir = $ClaudeConfigDir; settingsPath = $settingsPath; account = $Account
            client = $clientPath; envSet = [pscustomobject]@{}; envPrevious = [pscustomobject]@{}
            statusLineCommand = $null; previousStatusLine = $null; hadEnv = $false
        }
        if ($prev) {   # keep what we learned about the user's original settings
            $record.previousStatusLine = Get-Prop $prev 'previousStatusLine'
            $record.envPrevious = $(if (Get-Prop $prev 'envPrevious') { $prev.envPrevious } else { [pscustomobject]@{} })
            $record.hadEnv = [bool](Get-Prop $prev 'hadEnv')
        }

        # status line
        $cmd = (Get-CommandPath $PyExe) + ' "' + ("$AppDir\statusline.py").Replace('\', '/') + '" --config "' + $clientPath.Replace('\', '/') + '"'
        $current = Get-Prop $settings 'statusLine'
        $currentCmd = Get-Prop $current 'command'
        if ($current -and -not ("$currentCmd" -like '*claude-io-meter*statusline.py*') -and -not $prev) {
            $record.previousStatusLine = $current
            Warn "replaced your existing status line; the uninstaller puts it back"
        }
        Set-Prop $settings 'statusLine' ([pscustomobject]@{ type = 'command'; command = $cmd })
        $record.statusLineCommand = $cmd

        # OpenTelemetry -> /v1/logs (per-request tokens)
        $envObj = Get-Prop $settings 'env'
        if (-not $prev) { $record.hadEnv = [bool]$envObj }
        if ($null -eq $envObj) { $envObj = [pscustomobject]@{}; Set-Prop $settings 'env' $envObj }
        if (-not $NoTelemetryConfig) {
            $ours = "http://127.0.0.1:$Port/v1/logs"
            $conflict = @('OTEL_LOGS_EXPORTER', 'OTEL_EXPORTER_OTLP_ENDPOINT', 'OTEL_EXPORTER_OTLP_LOGS_ENDPOINT') | Where-Object {
                $v = Get-Prop $envObj $_
                $v -and -not ($prev -and (Get-Prop $prev.envSet $_) -eq $v) -and -not ($_ -eq 'OTEL_LOGS_EXPORTER' -and $v -eq 'otlp' -and -not (Get-Prop $envObj 'OTEL_EXPORTER_OTLP_ENDPOINT'))
            }
            if ($conflict) {
                Warn "Claude Code already exports telemetry somewhere else ($($conflict -join ', ')); leaving that alone."
                Warn "You'll get context and rate limits from the status line, but no per-request token counts."
            } else {
                $want = [ordered]@{
                    CLAUDE_CODE_ENABLE_TELEMETRY      = '1'
                    OTEL_LOGS_EXPORTER                = 'otlp'
                    OTEL_EXPORTER_OTLP_LOGS_PROTOCOL  = 'http/json'
                    OTEL_EXPORTER_OTLP_LOGS_ENDPOINT  = $ours
                    OTEL_EXPORTER_OTLP_LOGS_HEADERS   = "Authorization=Bearer $clientToken"
                    OTEL_LOGS_EXPORT_INTERVAL         = '5000'
                }
                foreach ($k in $want.Keys) {
                    $old = Get-Prop $envObj $k
                    $wasOurs = $prev -and (Get-Prop $prev.envSet $k) -eq $old
                    if ($null -ne $old -and $old -ne $want[$k] -and -not $wasOurs -and -not (Get-Prop $record.envPrevious $k)) {
                        Set-Prop $record.envPrevious $k $old
                    }
                    Set-Prop $envObj $k $want[$k]
                    Set-Prop $record.envSet $k $want[$k]
                }
            }
        }
        Write-Utf8NoBom $settingsPath ($settings | ConvertTo-Json -Depth 32)
        Info "status line and telemetry set in $settingsPath"

        $profiles = @($profiles | Where-Object { $_.claudeDir -ne $ClaudeConfigDir }) + $record
        Write-Utf8NoBom $profilesPath (ConvertTo-Json -InputObject @($profiles) -Depth 10)
    }

    # a new port: point the other profiles wired earlier at it as well
    $oldPort = Get-Prop $state 'port'
    if ($oldPort -and [int]$oldPort -ne $Port -and $profiles.Count -gt 0) {
        $oldUrl = "http://127.0.0.1:$oldPort/v1/logs"
        $newUrl = "http://127.0.0.1:$Port/v1/logs"
        foreach ($pr in $profiles) {
            if ($pr.claudeDir -eq $ClaudeConfigDir -and -not $SkipClaudeConfig) { continue }
            try {
                $c = Read-JsonFile $pr.client
                if ($c) { Set-Prop $c 'url' "http://127.0.0.1:$Port"; Write-Utf8NoBom $pr.client ($c | ConvertTo-Json) }
                $s = Read-JsonFile $pr.settingsPath
                $e = Get-Prop $s 'env'
                if ($e -and (Get-Prop $e 'OTEL_EXPORTER_OTLP_LOGS_ENDPOINT') -eq $oldUrl) {
                    Set-Prop $e 'OTEL_EXPORTER_OTLP_LOGS_ENDPOINT' $newUrl
                    if ($pr.envSet) { Set-Prop $pr.envSet 'OTEL_EXPORTER_OTLP_LOGS_ENDPOINT' $newUrl }
                    Write-Utf8NoBom $pr.settingsPath ($s | ConvertTo-Json -Depth 32)
                }
                Info "moved $($pr.claudeDir) to port $Port"
            } catch { Warn "couldn't update $($pr.claudeDir): $($_.Exception.Message)" }
        }
        Write-Utf8NoBom $profilesPath (ConvertTo-Json -InputObject @($profiles) -Depth 10)
    }

    # ------------------------------------------------------------------ 6. shortcut + Apps entry
    Step 6 "Adding Start menu shortcut and Settings > Apps entry"
    $dashUrl = "http://127.0.0.1:$Port/#token=$adminToken"
    Write-Utf8NoBom $Shortcut ("[InternetShortcut]`r`nURL=$dashUrl`r`nIconFile=$env:SystemRoot\System32\shell32.dll`r`nIconIndex=12`r`n")

    $sizeKb = [int]((Get-ChildItem -LiteralPath $Root -Recurse -File -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum / 1KB)
    $uninstallCmd = "powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$Root\uninstall.ps1`""
    New-Item -Path $UninstKey -Force | Out-Null
    $props = @{
        DisplayName          = $DisplayName
        DisplayVersion       = $Version
        Publisher            = 'gubapi'
        InstallLocation      = $Root
        InstallDate          = (Get-Date -Format 'yyyyMMdd')
        DisplayIcon          = "$env:SystemRoot\System32\shell32.dll,12"
        UninstallString      = $uninstallCmd
        QuietUninstallString = "$uninstallCmd -Quiet"
        URLInfoAbout         = "https://github.com/$Repo"
        HelpLink             = "https://github.com/$Repo#readme"
        Comments             = 'Self-hosted token meter for Claude Code'
    }
    foreach ($k in $props.Keys) { Set-ItemProperty -Path $UninstKey -Name $k -Value $props[$k] }
    foreach ($k in 'NoModify', 'NoRepair') { New-ItemProperty -Path $UninstKey -Name $k -Value 1 -PropertyType DWord -Force | Out-Null }
    New-ItemProperty -Path $UninstKey -Name 'EstimatedSize' -Value $sizeKb -PropertyType DWord -Force | Out-Null

    Write-Utf8NoBom (Join-Path $DataDir 'install.json') (([ordered]@{
        version = $Version; port = $Port; python = "$PyVersion-$arch"; repo = $Repo; ref = $Ref
        installedAt = (Get-Date).ToString('o')
    }) | ConvertTo-Json)

    # ------------------------------------------------------------------ done
    Write-Host ""
    Write-Host "  Done." -ForegroundColor Green
    Write-Host "  Dashboard:  $dashUrl"
    Write-Host "              (also in the Start menu as 'Claude IO Meter')" -ForegroundColor DarkGray
    if (-not $SkipClaudeConfig) {
        Write-Host "  Next:       start a new Claude Code session; the meter appears in its status line."
    }
    Write-Host "  Uninstall:  Settings > Apps > Installed apps > $DisplayName" -ForegroundColor DarkGray
    Write-Host ""
}

try {
    Install-ClaudeIoMeter
} catch {
    Write-Host ""
    Write-Host "  Install failed: $($_.Exception.Message)" -ForegroundColor Red
    Write-Host ""
}
