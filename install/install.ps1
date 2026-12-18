<#
.SYNOPSIS
    Installs (or upgrades) Claude I/O Meter for the current Windows user.

.DESCRIPTION
    One line, no admin rights:

        irm https://github.com/gubapi/claude-io-meter/releases/latest/download/install.ps1 | iex

    What it does, all under your user profile:
      * puts the app and a private copy of Python (embeddable 3.13, SHA-256 checked)
        in %LOCALAPPDATA%\Programs\claude-io-meter
      * creates the dashboard key in ...\claude-io-meter\data
      * starts the server now and at every sign-in (HKCU Run key)
      * connects your Claude Code profile: status line + OpenTelemetry settings in
        settings.json (the original is backed up first)
      * adds a "Claude IO Meter" Start menu shortcut to the dashboard
      * registers itself under Settings > Apps > Installed apps, so it can be
        uninstalled from there

    More accounts are added from the dashboard (Accounts button), with no restart.
    For another computer the dashboard gives a one-line command that runs this
    script in "connect" mode (-ServerUrl/-Token): it installs only Python, the status
    line and the mod there, from the GitHub release matching the server's version
    (verified like any install; never from the server), then connects that computer's
    Claude Code profile. The server only receives data and says which version it runs.

    Versions: installs the latest GitHub Release (or -Ref vX.Y.Z for a specific
    one). The release's app.zip is verified before anything is unpacked: its SHA-256
    must match the one GitHub lists, and GitHub must hold a build attestation saying
    the release workflow built it from this repository. With the GitHub CLI (gh)
    installed the signature is checked too; -Verify strict requires that. If no
    release can be found, nothing is installed. -Ref <branch> installs unverified
    source, for development only. The server then checks weekly for a newer release
    and installs it (verified the same way); change that in the dashboard, or pass
    -AutoUpdate release|weekly|off.

    To check this script itself before running it, download install.ps1 from the
    release and run: gh attestation verify install.ps1 -R gubapi/claude-io-meter

    When piping to iex you can't pass parameters, so each one also reads an
    environment variable (IOMETER_ACCOUNT, IOMETER_CLAUDE_DIR, IOMETER_PORT, ...).
#>
param(
    [string]$Account = $env:IOMETER_ACCOUNT,
    [string]$ClaudeConfigDir = $env:IOMETER_CLAUDE_DIR,
    [int]$Port = $(if ($env:IOMETER_PORT) { [int]$env:IOMETER_PORT } else { 0 }),
    [string]$Repo = $(if ($env:IOMETER_REPO) { $env:IOMETER_REPO } else { 'gubapi/claude-io-meter' }),
    [string]$Ref = $env:IOMETER_REF,
    [string]$SourceDir = $env:IOMETER_SOURCE,
    [string]$ServerUrl = $env:IOMETER_SERVER,
    [string]$Token = $env:IOMETER_CONNECT_TOKEN,
    [switch]$NoTelemetryConfig = ($env:IOMETER_NO_TELEMETRY -eq '1'),
    [switch]$NoLauncher = ($env:IOMETER_NO_LAUNCHER -eq '1'),
    [switch]$NoMod = ($env:IOMETER_NO_MOD -eq '1'),
    [switch]$SkipClaudeConfig = ($env:IOMETER_SKIP_CLAUDE -eq '1'),
    [string]$AutoUpdate = $env:IOMETER_AUTO_UPDATE,
    [string]$Verify = $(if ($env:IOMETER_VERIFY) { $env:IOMETER_VERIFY } else { '' }),
    [switch]$Update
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
    $ConnectMode = [bool]$ServerUrl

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
        if (-not $path -or -not (Test-Path -LiteralPath $path)) { return $null }
        $raw = [IO.File]::ReadAllText($path)
        if ([string]::IsNullOrWhiteSpace($raw)) { return $null }
        return ($raw | ConvertFrom-Json)
    }

    function Get-Prop($obj, $name) {
        if ($null -ne $obj -and $obj.PSObject.Properties[$name]) { return $obj.$name }
        return $null
    }

    function Stop-IoMeterServer {
        $script:IoMeterServerStopped = $true
        $procs = Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" -ErrorAction SilentlyContinue |
            Where-Object { $_.CommandLine -and $_.CommandLine -like "*$AppDir*server.py*" }
        foreach ($p in $procs) {
            Info "stopping running server (pid $($p.ProcessId))"
            Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
        }
        Stop-IoMeterTray
        if ($procs) { Start-Sleep -Milliseconds 700 }
    }

    function Stop-IoMeterTray {
        # the tray icon is a hidden powershell.exe running app\tray.ps1; the new server starts a fresh one
        Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
            Where-Object { $_.CommandLine -and $_.CommandLine -like "*$AppDir*tray.ps1*" } |
            ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    }

    function Test-PortFree($p) {
        try {
            $l = New-Object Net.Sockets.TcpListener ([Net.IPAddress]::Loopback), $p
            $l.Start(); $l.Stop(); return $true
        } catch { return $false }
    }

    function Get-Url($url, $outFile) {
        $wc = New-Object Net.WebClient
        if ($url -match '^https?://(127\.0\.0\.1|localhost|\[::1\])') { $wc.Proxy = $null }
        try { $wc.DownloadFile($url, $outFile) } finally { $wc.Dispose() }
    }

    # ------------------------------------------------------------------ verified releases
    # Same checks as app/verify.py: nothing from a release is unpacked or run before
    # its SHA-256 matches GitHub's listing and its build attestation names this
    # repository's release workflow (and, with gh, its signature checks out).
    $GhApi = $(if ($env:IOMETER_UPDATE_API) { $env:IOMETER_UPDATE_API.TrimEnd('/') } else { 'https://api.github.com' })
    $ReleaseWorkflow = '.github/workflows/release.yml'

    function Test-SafeUrl($url) {
        return ($url -match '^https://') -or ($url -match '^http://(127\.0\.0\.1|localhost|\[::1\])[:/]')
    }

    function Get-Bytes($url) {
        if (-not (Test-SafeUrl $url)) { throw "refusing a download that isn't over HTTPS: $url" }
        $wc = New-Object Net.WebClient
        $wc.Headers['User-Agent'] = 'claude-io-meter-installer'
        $wc.Headers['Accept'] = 'application/vnd.github+json'
        if ($env:GITHUB_TOKEN -and $url -like "$GhApi/*") { $wc.Headers['Authorization'] = "Bearer $($env:GITHUB_TOKEN)" }
        if ($url -match '^https?://(127\.0\.0\.1|localhost|\[::1\])') { $wc.Proxy = $null }
        try { return , $wc.DownloadData($url) }
        catch [Net.WebException] {
            $r = $_.Exception.Response
            if ($r -and [int]$r.StatusCode -eq 404) { return $null }
            throw
        } finally { $wc.Dispose() }
    }

    function Get-Json($url) {
        $b = Get-Bytes $url
        if ($null -eq $b) { return $null }
        return ([Text.Encoding]::UTF8.GetString($b) | ConvertFrom-Json)
    }

    function ConvertFrom-Snappy([byte[]]$d) {
        # raw snappy, the encoding of GitHub's .json.sn attestation bundles
        $pos = 0; $n = 0; $shift = 0
        do { $b = $d[$pos]; $pos++; $n = $n -bor (($b -band 0x7F) -shl $shift); $shift += 7 } while (($b -band 0x80) -and $shift -le 35)
        $out = New-Object 'System.Collections.Generic.List[byte]' $n
        while ($pos -lt $d.Length) {
            $tag = $d[$pos]; $pos++
            $kind = $tag -band 3
            if ($kind -eq 0) {
                $len = $tag -shr 2
                if ($len -ge 60) { $extra = $len - 59; $len = 0; for ($i = 0; $i -lt $extra; $i++) { $len = $len -bor ([int]$d[$pos + $i] -shl (8 * $i)) }; $pos += $extra }
                $len++
                if ($pos + $len -gt $d.Length) { throw 'attestation bundle is truncated' }
                for ($i = 0; $i -lt $len; $i++) { $out.Add($d[$pos + $i]) }
                $pos += $len; continue
            }
            if ($kind -eq 1) { $len = (($tag -shr 2) -band 7) + 4; $off = (($tag -shr 5) -shl 8) -bor $d[$pos]; $pos += 1 }
            elseif ($kind -eq 2) { $len = ($tag -shr 2) + 1; $off = [int]$d[$pos] -bor ([int]$d[$pos + 1] -shl 8); $pos += 2 }
            else { $len = ($tag -shr 2) + 1; $off = [BitConverter]::ToInt32($d, $pos); $pos += 4 }
            if ($off -le 0 -or $off -gt $out.Count) { throw 'attestation bundle is corrupt' }
            for ($i = 0; $i -lt $len; $i++) { $out.Add($out[$out.Count - $off]) }
        }
        if ($out.Count -ne $n) { throw 'attestation bundle is corrupt' }
        return , $out.ToArray()
    }

    function Test-Statement($st, $hex, $name, $tag) {
        # returns $null when the statement fits this asset, else why not
        if ($st.predicateType -ne 'https://slsa.dev/provenance/v1') { return 'not a build provenance attestation' }
        $match = @($st.subject | Where-Object { $_.digest.sha256 -eq $hex -and (("$($_.name)" -split '/')[-1]) -ceq $name })
        if (-not $match) { return 'the attestation is for different bytes' }
        $wf = $st.predicate.buildDefinition.externalParameters.workflow
        if ("$($wf.repository)".TrimEnd('/') -ne "https://github.com/$Repo") { return "built from another repository ($($wf.repository))" }
        if ($wf.path -cne $ReleaseWorkflow) { return "built by another workflow ($($wf.path))" }
        if ($wf.ref -cne 'refs/heads/main' -and $wf.ref -cne "refs/tags/$tag") { return "built from $($wf.ref), not main or $tag" }
        return $null
    }

    function Test-ReleaseAsset([string]$File, $Asset, [string]$Tag) {
        $name = $Asset.name
        if ("$($Asset.digest)" -notmatch '^sha256:([0-9a-f]{64})$') { throw "The release doesn't list a SHA-256 for $name, so it can't be verified." }
        $want = $Matches[1]
        $hex = (Get-FileHash -Algorithm SHA256 -LiteralPath $File).Hash.ToLowerInvariant()
        if ($hex -ne $want) { throw "$name doesn't match the SHA-256 GitHub lists for it; nothing was installed." }
        $att = Get-Json "$GhApi/repos/$Repo/attestations/sha256:$hex"
        if (-not $att -or -not $att.attestations) { throw "GitHub has no build attestation for this $name; nothing was installed." }
        $chosen = $null; $why = 'none could be read'; $commit = $null; $ref = $null
        foreach ($a in @($att.attestations)) {
            $bundle = Get-Prop $a 'bundle'
            if (-not $bundle -and (Get-Prop $a 'bundle_url') -and (Test-SafeUrl $a.bundle_url)) {
                try {
                    $raw = Get-Bytes $a.bundle_url
                    if ($raw -and $raw[0] -ne 123) { $raw = ConvertFrom-Snappy $raw }   # 123 = '{'
                    if ($raw) { $bundle = [Text.Encoding]::UTF8.GetString($raw) | ConvertFrom-Json }
                } catch { $why = "a bundle couldn't be read" }
            }
            if (-not $bundle) { continue }
            $dsse = $bundle.dsseEnvelope
            if ($dsse.payloadType -ne 'application/vnd.in-toto+json' -or -not $dsse.signatures) { $why = 'not a signed in-toto statement'; continue }
            try { $st = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($dsse.payload)) | ConvertFrom-Json }
            catch { $why = "a statement couldn't be read"; continue }
            $problem = Test-Statement $st $hex $name $Tag
            if ($problem) { $why = $problem; continue }
            $chosen = $bundle
            $ref = $st.predicate.buildDefinition.externalParameters.workflow.ref
            $commit = @($st.predicate.buildDefinition.resolvedDependencies | ForEach-Object { $_.digest.gitCommit } | Where-Object { $_ })[0]
            break
        }
        if (-not $chosen) { throw "No attestation for this $name came from $Repo's release workflow ($why); nothing was installed." }
        $signature = 'not checked (gh not available)'
        $gh = $null
        if ($env:IOMETER_GH -ne 'none') {
            if ($env:IOMETER_GH -and (Test-Path -LiteralPath $env:IOMETER_GH)) { $gh = $env:IOMETER_GH }
            elseif (-not $env:IOMETER_GH) { $gh = (Get-Command gh -ErrorAction SilentlyContinue | Select-Object -First 1).Source }
        }
        if ($gh) {
            $bundleFile = "$File.bundle.json"
            Write-Utf8NoBom $bundleFile ($chosen | ConvertTo-Json -Depth 30 -Compress)
            $eap = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
            $out = & $gh attestation verify $File --repo $Repo --signer-workflow "$Repo/$ReleaseWorkflow" --bundle $bundleFile 2>&1 | Out-String
            $code = $LASTEXITCODE
            $ErrorActionPreference = $eap
            Remove-Item -LiteralPath $bundleFile -Force -ErrorAction SilentlyContinue
            if ($code -ne 0) {
                $last = @($out.Trim() -split "`r?`n")[-1]
                throw "gh attestation verify rejected ${name}: $last"
            }
            $signature = 'signature checked by gh'
        } elseif ($Verify -eq 'strict') {
            throw ("Strict verification needs the GitHub CLI (gh). To check by hand: download $name from " +
                   "https://github.com/$Repo/releases/tag/$Tag, then run: gh attestation verify $name -R $Repo --signer-workflow $Repo/$ReleaseWorkflow")
        }
        return [ordered]@{ tag = $Tag; asset = $name; sha256 = $hex; commit = $commit; ref = $ref
                           workflow = $ReleaseWorkflow; signature = $signature
                           policy = $(if ($Verify) { $Verify } else { 'auto' }); by = 'installer'
                           checked_at = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() }
    }

    # ------------------------------------------------------------------ checks
    if ([Environment]::OSVersion.Platform -ne 'Win32NT') { throw "This installer is for Windows. See the README for macOS/Linux." }
    $arch = $env:PROCESSOR_ARCHITECTURE
    if ($env:PROCESSOR_ARCHITEW6432) { $arch = $env:PROCESSOR_ARCHITEW6432 }
    if (-not $PyBuilds.ContainsKey($arch)) { throw "Unsupported CPU architecture: $arch (need AMD64 or ARM64)." }
    if ($AutoUpdate -eq 'push') { $AutoUpdate = 'release' }
    if ($AutoUpdate -and $AutoUpdate -notin 'release', 'weekly', 'off') { throw "-AutoUpdate must be release, weekly or off." }
    if ($Verify -and $Verify -notin 'auto', 'strict') { throw "-Verify must be auto or strict." }
    if ($Update) { $SkipClaudeConfig = $true }
    if ($ConnectMode) {
        $ServerUrl = $ServerUrl.TrimEnd('/')
        if (-not $Token) { throw "-ServerUrl needs -Token (copy the command from the dashboard's Accounts panel)." }
    }

    $hasServer = Test-Path -LiteralPath (Join-Path $AppDir 'server.py')
    $title = $(if ($ConnectMode) { "connect this computer to $ServerUrl" } elseif ($hasServer) { 'upgrade' } else { 'install' })
    Write-Host ""
    Write-Host ("  {0} - {1}" -f $DisplayName, $title) -ForegroundColor White
    Write-Host ("  {0}" -f $Root) -ForegroundColor DarkGray
    Write-Host ""

    New-Item -ItemType Directory -Force -Path $Root, $AppDir, $DataDir | Out-Null
    $state = Read-JsonFile (Join-Path $DataDir 'install.json')
    if (-not $Port) { $Port = $(if (Get-Prop $state 'port') { [int](Get-Prop $state 'port') } else { 8787 }) }

    # ------------------------------------------------------------------ 1. app files
    $tmp = Join-Path $env:TEMP ("claude-io-meter-" + [Guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $tmp | Out-Null
    try {
        if ($ConnectMode -and $hasServer) {
            Step 1 "App already installed here; using it"
        } else {
            if ($SourceDir) {
                Step 1 "Getting the app"
                $src = (Resolve-Path $SourceDir).Path
                Info "from local folder $src"
            } elseif ($Ref -and $Ref -notmatch '^v\d+\.\d+\.\d+') {
                # a branch or commit: development only, never verified, never automatic
                Step 1 "Getting the app ($Repo@$Ref)"
                Warn "installing unverified source from '$Ref' (development only; releases are verified)"
                $zip = Join-Path $tmp 'src.zip'
                Get-Url "https://github.com/$Repo/archive/$Ref.zip" $zip
                Expand-Archive -LiteralPath $zip -DestinationPath (Join-Path $tmp 'x') -Force
                $src = (Get-ChildItem -LiteralPath (Join-Path $tmp 'x') -Directory | Select-Object -First 1).FullName
            } else {
                $rel = $null
                try {
                    if ($Ref) { $rel = Get-Json "$GhApi/repos/$Repo/releases/tags/$Ref" }
                    if (-not $rel -and $Ref -and $ConnectMode) {
                        # the server's version was never published (a development build): the latest release
                        Warn "$Ref isn't a published release; using the latest one"
                        $Ref = $null
                    }
                    if (-not $Ref) { $rel = Get-Json "$GhApi/repos/$Repo/releases/latest" }
                } catch { throw "Couldn't reach GitHub to find the release ($($_.Exception.Message)). Nothing was changed; try again later." }
                if (-not $rel) {
                    throw $(if ($Ref) { "There's no release $Ref in $Repo. Nothing was changed." }
                            else { "$Repo has no published release yet. Nothing was changed (use -Ref <branch> for an unverified development install)." })
                }
                $tag = $rel.tag_name
                Step 1 "Getting the app ($Repo $tag, verified)"
                $asset = @($rel.assets | Where-Object { $_.name -ceq 'app.zip' })[0]
                if (-not $asset) { throw "Release $tag has no app.zip package to verify. Nothing was changed." }
                $zip = Join-Path $tmp 'app.zip'
                $bytes = Get-Bytes $asset.browser_download_url
                if (-not $bytes) { throw "Couldn't download $tag. Nothing was changed." }
                [IO.File]::WriteAllBytes($zip, $bytes)
                $evidence = Test-ReleaseAsset $zip $asset $tag
                Info "app.zip matches the release's SHA-256 and was built by $Repo's release workflow ($($evidence.signature))"
                Expand-Archive -LiteralPath $zip -DestinationPath (Join-Path $tmp 'x') -Force
                $src = (Get-ChildItem -LiteralPath (Join-Path $tmp 'x') -Directory | Select-Object -First 1).FullName
                Write-Utf8NoBom (Join-Path $src 'app\RELEASE.json') ($evidence | ConvertTo-Json)
            }
            if ($ConnectMode) {
                # this computer only runs the status line and the mod; the server is elsewhere
                $clientFiles = 'statusline.py', 'connect.py', 'verify.py', 'VERSION',
                               'mod\.claude-plugin\marketplace.json', 'mod\io-meter\.claude-plugin\plugin.json',
                               'mod\io-meter\hooks\hooks.json', 'mod\io-meter\hooks\register.js'
                foreach ($f in $clientFiles) { if (-not (Test-Path -LiteralPath (Join-Path $src "app\$f"))) { throw "Source is missing app\$f" } }
                $backup = Join-Path $Root 'app.previous-client'
                if (Test-Path -LiteralPath (Join-Path $AppDir 'connect.py')) {
                    Remove-Item -LiteralPath $backup -Recurse -Force -ErrorAction SilentlyContinue
                    Copy-Item -LiteralPath $AppDir -Destination $backup -Recurse -Force
                }
                foreach ($f in $clientFiles + @('RELEASE.json')) {
                    $from = Join-Path $src "app\$f"
                    if (-not (Test-Path -LiteralPath $from)) { Remove-Item -LiteralPath (Join-Path $AppDir $f) -Force -ErrorAction SilentlyContinue; continue }
                    $to = Join-Path $AppDir $f
                    New-Item -ItemType Directory -Force -Path (Split-Path $to) | Out-Null
                    Copy-Item -LiteralPath $from -Destination $to -Force
                }
                foreach ($f in 'uninstall.ps1', 'install.ps1') {
                    $from = Join-Path $src "install\$f"
                    if (Test-Path -LiteralPath $from) { Copy-Item -LiteralPath $from -Destination (Join-Path $Root $f) -Force }
                }
                Info "client only: data goes to $ServerUrl"
            } else {
                foreach ($f in 'app\server.py', 'app\statusline.py', 'app\connect.py', 'app\dashboard.html', 'app\VERSION', 'install\uninstall.ps1') {
                    if (-not (Test-Path -LiteralPath (Join-Path $src $f))) { throw "Source is missing $f" }
                }
                Stop-IoMeterServer
                # evidence goes with the files it describes: none from an unverified source
                if (-not (Test-Path -LiteralPath (Join-Path $src 'app\RELEASE.json'))) {
                    Remove-Item -LiteralPath (Join-Path $AppDir 'RELEASE.json') -Force -ErrorAction SilentlyContinue
                }
                Copy-Item -Path (Join-Path $src 'app\*') -Destination $AppDir -Recurse -Force
                Copy-Item -LiteralPath (Join-Path $src 'install\uninstall.ps1') -Destination (Join-Path $Root 'uninstall.ps1') -Force
                Copy-Item -LiteralPath (Join-Path $src 'install\install.ps1') -Destination (Join-Path $Root 'install.ps1') -Force -ErrorAction SilentlyContinue
            }
        }
        $Version = (Get-Content -LiteralPath (Join-Path $AppDir 'VERSION') -TotalCount 1).Trim()
        Info "version $Version"
    } finally {
        Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
    }

    # ------------------------------------------------------------------ 2. python
    $PyExe  = Join-Path $PyDir 'python.exe'
    $PywExe = Join-Path $PyDir 'pythonw.exe'
    if ((Test-Path -LiteralPath $PywExe) -and (Get-Prop $state 'python') -eq "$PyVersion-$arch") {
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
        if ($hasServer -and -not $ConnectMode) { Stop-IoMeterServer }
        if (Test-Path -LiteralPath $PyDir) { Remove-Item -LiteralPath $PyDir -Recurse -Force }
        Expand-Archive -LiteralPath $pyZip -DestinationPath $PyDir -Force
        Remove-Item -LiteralPath $pyZip -Force
    }
    $connectPy = Join-Path $AppDir 'connect.py'

    $adminToken = $null
    if (-not $ConnectMode) {
        # -------------------------------------------------------------- 3. dashboard key
        Step 3 "Setting up the dashboard key"
        $accountsPath = Join-Path $DataDir 'accounts.json'
        $accounts = Read-JsonFile $accountsPath
        if ($null -eq $accounts) { $accounts = [pscustomobject]@{} }
        if ($null -eq (Get-Prop $accounts 'tokens'))  { $accounts | Add-Member -NotePropertyName tokens  -NotePropertyValue ([pscustomobject]@{}) }
        if ($null -eq (Get-Prop $accounts 'aliases')) { $accounts | Add-Member -NotePropertyName aliases -NotePropertyValue ([pscustomobject]@{}) }
        # keys have roles: the dashboard key (admin) manages and reads; a profile sends
        # with a collector key that can do nothing else (see Auth in server.py)
        $acctToken = $null
        $collectorToken = $null
        foreach ($p in $accounts.tokens.PSObject.Properties) {
            $role = Get-Prop $p.Value 'role'
            $isAdmin = ($role -eq 'admin') -or (-not $role -and (Get-Prop $p.Value 'admin') -eq $true)
            if ($isAdmin -and -not $adminToken) { $adminToken = $p.Name }
            if ($Account -and $role -ne 'reader' -and (Get-Prop $p.Value 'account') -eq $Account -and -not $acctToken) { $acctToken = $p.Name }
            if (-not $Account -and $role -eq 'collector' -and -not (Get-Prop $p.Value 'account') -and (Get-Prop $p.Value 'note') -eq 'default profile' -and -not $collectorToken) { $collectorToken = $p.Name }
        }
        $now = (Get-Date).ToString('s')
        if (-not $adminToken) {
            $adminToken = New-Token
            $accounts.tokens | Add-Member -NotePropertyName $adminToken -NotePropertyValue ([pscustomobject]@{ admin = $true; role = 'admin'; note = 'dashboard'; created = $now })
            Info "created the dashboard key"
        }
        if ($Account -and -not $acctToken) {
            $acctToken = New-Token
            $accounts.tokens | Add-Member -NotePropertyName $acctToken -NotePropertyValue ([pscustomobject]@{ account = $Account; role = 'collector'; created = $now })
            Info "created a key for account '$Account'"
        }
        if (-not $Account -and -not $collectorToken) {
            $collectorToken = New-Token
            $accounts.tokens | Add-Member -NotePropertyName $collectorToken -NotePropertyValue ([pscustomobject]@{ role = 'collector'; note = 'default profile'; created = $now })
            Info "created a sending key for this profile"
        }
        Write-Utf8NoBom $accountsPath ($accounts | ConvertTo-Json -Depth 10)
        $clientToken = $(if ($acctToken) { $acctToken } else { $collectorToken })
        $clientUrl = "http://127.0.0.1:$Port"

        # automatic updates: weekly unless told otherwise; an explicit -AutoUpdate always wins
        $configPath = Join-Path $DataDir 'config.json'
        $config = Read-JsonFile $configPath
        if ($null -eq $config) { $config = [pscustomobject]@{} }
        if ($null -eq (Get-Prop $config 'updates')) { $config | Add-Member -NotePropertyName updates -NotePropertyValue ([pscustomobject]@{}) }
        $mode = Get-Prop $config.updates 'mode'
        if ($AutoUpdate) { $mode = $AutoUpdate } elseif (-not $mode) { $mode = 'weekly' }
        if ($config.updates.PSObject.Properties['mode']) { $config.updates.mode = $mode }
        else { $config.updates | Add-Member -NotePropertyName mode -NotePropertyValue $mode }
        if ($Verify) {   # the updater checks packages the same way from now on
            if ($config.updates.PSObject.Properties['verify']) { $config.updates.verify = $Verify }
            else { $config.updates | Add-Member -NotePropertyName verify -NotePropertyValue $Verify }
        }
        Write-Utf8NoBom $configPath ($config | ConvertTo-Json -Depth 5)
        Info "automatic updates: $mode"

        # -------------------------------------------------------------- 4. server + autostart
        Step 4 "Starting the server on 127.0.0.1:$Port"
        Stop-IoMeterServer
        if (-not (Test-PortFree $Port)) {
            throw "Port $Port is already in use. Re-run with -Port <n> (or `$env:IOMETER_PORT='<n>')."
        }
        $dbPath  = Join-Path $DataDir 'iometer.db'
        $logPath = Join-Path $DataDir 'server.log'
        $serverArgs = @("`"$AppDir\server.py`"", '--port', $Port, '--db', "`"$dbPath`"",
                        '--accounts', "`"$accountsPath`"", '--data-dir', "`"$DataDir`"", '--log', "`"$logPath`"")
        if (-not (Test-Path $RunKey)) { New-Item -Path $RunKey -Force | Out-Null }   # missing on brand-new profiles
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

        # a new port: point every profile connected earlier at it
        $oldPort = Get-Prop $state 'port'
        if ($oldPort -and [int]$oldPort -ne $Port) {
            $out = (& $PyExe $connectPy --data-dir $DataDir move --from "http://127.0.0.1:$oldPort" --to $clientUrl 2>&1 | Out-String).Trim()
            if ($out) { Info $out }
        }
    } else {
        $clientToken = $Token
        $clientUrl = $ServerUrl
    }

    # ------------------------------------------------------------------ 5. Claude Code profile
    if ($Update) {
        # Updates leave Claude Code's settings alone; the restarted server adds what a new
        # version wires (such as the mod) to profiles once, and nothing else.
        Step 5 "Leaving Claude Code settings as they are (update)"
    } elseif ($SkipClaudeConfig) {
        Step 5 "Skipping Claude Code settings (-SkipClaudeConfig)"
    } else {
        $who = $(if ($Account) { " as '$Account'" } else { '' })
        Step 5 "Connecting Claude Code$who"
        $wireArgs = @($connectPy, '--data-dir', $DataDir, 'wire', '--server', $clientUrl, '--token', $clientToken)
        if ($Account) { $wireArgs += @('--account', $Account) }
        if ($ClaudeConfigDir) {
            if ($ClaudeConfigDir.StartsWith('~')) { $ClaudeConfigDir = $HOME + $ClaudeConfigDir.Substring(1) }
            $wireArgs += @('--config-dir', $ClaudeConfigDir)
        }
        if ($NoTelemetryConfig) { $wireArgs += '--no-telemetry' }
        if ($NoLauncher) { $wireArgs += '--no-launcher' }
        if ($NoMod) { $wireArgs += '--no-mod' }
        $out = (& $PyExe @wireArgs 2>&1 | Out-String).Trim()
        $code = $LASTEXITCODE
        if ($out) { $out -split "`n" | ForEach-Object { Info $_.TrimEnd() } }
        if ($code -ne 0) { throw "Couldn't connect the Claude Code profile: $out" }
        if (-not $NoMod) {
            # profiles connected by an earlier version (Accounts) get the mod too
            $ref = (& $PyExe $connectPy --data-dir $DataDir refresh 2>&1 | Out-String).Trim()
            if ($ref -and $ref -notlike '*nothing to do*') { $ref -split "`n" | ForEach-Object { Info $_.TrimEnd() } }
        }
    }

    # ------------------------------------------------------------------ 6. shortcut + Apps entry
    Step 6 "Adding the Settings > Apps entry$(if (-not $ConnectMode) { ' and Start menu shortcut' })"
    if (-not $ConnectMode) {
        $dashUrl = "http://127.0.0.1:$Port/#token=$adminToken"
        Write-Utf8NoBom $Shortcut ("[InternetShortcut]`r`nURL=$dashUrl`r`nIconFile=$env:SystemRoot\System32\shell32.dll`r`nIconIndex=12`r`n")
    }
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

    $newState = [ordered]@{ version = $Version; python = "$PyVersion-$arch"; repo = $Repo
                            mode = $(if ($ConnectMode -and -not $hasServer) { 'client' } else { 'server' })
                            installedAt = (Get-Date).ToString('o') }
    if (-not $ConnectMode) { $newState.port = $Port } elseif (Get-Prop $state 'port') { $newState.port = $state.port }
    Write-Utf8NoBom (Join-Path $DataDir 'install.json') ($newState | ConvertTo-Json)

    # ------------------------------------------------------------------ done
    Write-Host ""
    Write-Host "  Done." -ForegroundColor Green
    if (-not $ConnectMode) {
        # never print the key: this output can end up in data\update.log, a terminal transcript or a CI log
        Write-Host "  Dashboard:  Start menu > 'Claude IO Meter' (opens it signed in)"
        Write-Host "              http://127.0.0.1:$Port" -ForegroundColor DarkGray
        Write-Host "  Accounts:   add more from the dashboard's Accounts button; no restart needed." -ForegroundColor DarkGray
    }
    if (-not $SkipClaudeConfig) {
        Write-Host "  Next:       start a new Claude Code session; the meter appears in its status line."
    }
    if ($Update) { Write-Host "  Updated to $Version." }
    Write-Host "  Uninstall:  Settings > Apps > Installed apps > $DisplayName" -ForegroundColor DarkGray
    Write-Host ""
}

$script:IoMeterServerStopped = $false
$global:IoMeterInstallFailed = $false
try {
    Install-ClaudeIoMeter
} catch {
    $global:IoMeterInstallFailed = $true
    $global:IoMeterInstallError = "$($_.Exception.Message) (line $($_.InvocationInfo.ScriptLineNumber): $("$($_.InvocationInfo.Line)".Trim()))"
    Write-Host ""
    Write-Host "  Install failed: $($_.Exception.Message)" -ForegroundColor Red
    Write-Host ""
    # never leave the meter down: if we stopped the server, start whatever is installed
    if ($script:IoMeterServerStopped) {
        $run = (Get-ItemProperty -Path 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run' -Name 'ClaudeIoMeter' -ErrorAction SilentlyContinue).ClaudeIoMeter
        if ($run) {
            Start-Process -FilePath "$env:SystemRoot\System32\cmd.exe" -ArgumentList "/c start `"`" $run" -WindowStyle Hidden
            Write-Host "  The previous server was started again." -ForegroundColor DarkGray
        }
    }
}
