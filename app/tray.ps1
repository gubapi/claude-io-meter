<#
.SYNOPSIS
    Claude I/O Meter tray icon (Windows).

.DESCRIPTION
    Shows the 5-hour limit as a small ring with the percentage, next to the clock.
    Hover for both windows and the reset time; double-click to open the dashboard.
    The server starts this at sign-in (Settings > Tray icon turns it off). Only one
    copy runs at a time; it closes itself when the icon is turned off.

    -SelfTest draws the icon once to a PNG, prints what it read, and exits (used by CI).
#>
param(
    [int]$Port = 8787,
    [string]$DataDir = '',
    [string]$Accounts = '',
    [switch]$SelfTest,
    [string]$OutFile = ''
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
Add-Type -Namespace IoMeter -Name Native -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("user32.dll")]
public static extern bool DestroyIcon(System.IntPtr handle);
'@

if (-not $SelfTest) {
    $created = $false
    $script:Mutex = [System.Threading.Mutex]::new($true, 'Local\ClaudeIoMeterTray', [ref]$created)
    if (-not $created) { return }   # already running
}

$script:Token = $env:IOMETER_TRAY_TOKEN
$script:Port = $Port
$script:Failures = 0
$script:LastHandle = [IntPtr]::Zero

function Read-Json($path) {
    if (-not $path -or -not (Test-Path -LiteralPath $path)) { return $null }
    try { return ([IO.File]::ReadAllText($path) | ConvertFrom-Json) } catch { return $null }
}

function Update-Connection {
    # after a port change or new keys: re-read what the installer and server wrote
    $inst = if ($DataDir) { Read-Json (Join-Path $DataDir 'install.json') } else { $null }
    if ($inst -and $inst.port) { $script:Port = [int]$inst.port }
    $acc = Read-Json $Accounts
    if ($acc -and $acc.tokens) {
        foreach ($p in $acc.tokens.PSObject.Properties) {
            if ($p.Value.admin -eq $true) { $script:Token = $p.Name; break }
        }
    }
}

function Get-Glance {
    $wc = New-Object Net.WebClient
    $wc.Proxy = $null
    $wc.Encoding = [Text.Encoding]::UTF8
    if ($script:Token) { $wc.Headers.Add('Authorization', "Bearer $($script:Token)") }
    try { return ($wc.DownloadString("http://127.0.0.1:$($script:Port)/api/glance") | ConvertFrom-Json) }
    finally { $wc.Dispose() }
}

function Get-Color($pct) {
    if ($null -eq $pct) { return [Drawing.Color]::FromArgb(255, 108, 112, 134) }
    if ($pct -lt 50) { return [Drawing.Color]::FromArgb(255, 166, 227, 161) }
    if ($pct -lt 80) { return [Drawing.Color]::FromArgb(255, 249, 226, 175) }
    return [Drawing.Color]::FromArgb(255, 243, 139, 168)
}

function New-MeterBitmap($pct, [bool]$alert) {
    $size = 32
    $bmp = New-Object Drawing.Bitmap $size, $size
    $g = [Drawing.Graphics]::FromImage($bmp)
    $g.SmoothingMode = [Drawing.Drawing2D.SmoothingMode]::AntiAlias
    $g.TextRenderingHint = [Drawing.Text.TextRenderingHint]::AntiAliasGridFit
    $g.Clear([Drawing.Color]::Transparent)
    $track = New-Object Drawing.Pen ([Drawing.Color]::FromArgb(255, 69, 71, 90)), 4
    $g.DrawEllipse($track, 3, 3, 26, 26)
    $color = Get-Color $pct
    if ($null -ne $pct) {
        $arc = New-Object Drawing.Pen $color, 4
        $arc.StartCap = [Drawing.Drawing2D.LineCap]::Round
        $arc.EndCap = [Drawing.Drawing2D.LineCap]::Round
        $sweep = [Math]::Max(4, [Math]::Min(360, 360 * $pct / 100))
        $g.DrawArc($arc, 3, 3, 26, 26, -90, $sweep)
        $arc.Dispose()
    }
    $text = if ($null -eq $pct) { '-' } elseif ($pct -ge 100) { '!' } else { [string][int][Math]::Floor($pct) }
    $fontSize = if ($text.Length -ge 2) { 10 } else { 12 }
    $font = New-Object Drawing.Font 'Segoe UI', $fontSize, ([Drawing.FontStyle]::Bold), ([Drawing.GraphicsUnit]::Pixel)
    $fmt = New-Object Drawing.StringFormat
    $fmt.Alignment = [Drawing.StringAlignment]::Center
    $fmt.LineAlignment = [Drawing.StringAlignment]::Center
    $brush = New-Object Drawing.SolidBrush ([Drawing.Color]::FromArgb(255, 205, 214, 244))
    $g.DrawString($text, $font, $brush, (New-Object Drawing.RectangleF 0, 1, $size, $size), $fmt)
    if ($alert) {   # small dot: something needs attention (health issue or update)
        $dot = New-Object Drawing.SolidBrush ([Drawing.Color]::FromArgb(255, 250, 179, 135))
        $g.FillEllipse($dot, 23, 0, 9, 9)
        $dot.Dispose()
    }
    $brush.Dispose(); $font.Dispose(); $track.Dispose(); $g.Dispose()
    return $bmp
}

function Format-Until($ts) {
    if (-not $ts) { return '' }
    $secs = [double]$ts - [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()   # [int] overflows on far-off times
    if ($secs -le 0 -or $secs -gt 400 * 86400) { return '' }
    $d = [Math]::Floor($secs / 86400); $h = [Math]::Floor(($secs % 86400) / 3600); $m = [Math]::Floor(($secs % 3600) / 60)
    if ($d -gt 0) { return "${d}d ${h}h" }
    if ($h -gt 0) { return "${h}h ${m}m" }
    return "${m}m"
}

function Get-Tooltip($glance) {
    if (-not $glance -or -not $glance.accounts -or $glance.accounts.Count -eq 0) { return 'Claude I/O Meter: no limit data yet' }
    $lines = @()
    foreach ($a in @($glance.accounts | Select-Object -First 2)) {
        $who = if ($a.account -and $a.account -ne 'default') { "$($a.account) " } else { '' }
        $five = if ($null -ne $a.five_hour_pct) { "5h $([int]$a.five_hour_pct)%" } else { '5h -' }
        $left = Format-Until $a.five_hour_resets
        if ($left) { $five += " ($left)" }
        if ($a.five_hour_ts -and ([DateTimeOffset]::UtcNow.ToUnixTimeSeconds() - $a.five_hour_ts) -gt 900) { $five += ' old' }
        $week = if ($null -ne $a.seven_day_pct) { " 7d $([int]$a.seven_day_pct)%" } else { '' }
        $lines += "$who$five$week"
    }
    $tip = ($lines -join "`n")
    if ($tip.Length -gt 63) { $tip = $tip.Substring(0, 63) }   # NotifyIcon.Text limit
    return $tip
}

function Open-Dashboard($open) {
    $url = "http://127.0.0.1:$($script:Port)/#token=$($script:Token)"
    if ($open) { $url += "&open=$open" }
    Start-Process $url
}

# ---------------------------------------------------------------- self-test (CI)
if ($SelfTest) {
    $glance = $null
    try { $glance = Get-Glance } catch { Update-Connection; try { $glance = Get-Glance } catch { } }
    $pct = if ($glance -and $glance.worst) { $glance.worst.five_hour_pct } else { 62 }
    $bmp = New-MeterBitmap $pct $true
    if ($OutFile) { $bmp.Save($OutFile, [Drawing.Imaging.ImageFormat]::Png) }
    $h = $bmp.GetHicon(); [IoMeter.Native]::DestroyIcon($h) | Out-Null; $bmp.Dispose()
    [pscustomobject]@{ ok = $true; reached = [bool]$glance; tooltip = (Get-Tooltip $glance); port = $script:Port } | ConvertTo-Json -Compress
    return
}

# ---------------------------------------------------------------- the icon
$icon = New-Object Windows.Forms.NotifyIcon
$icon.Text = 'Claude I/O Meter'
$icon.Visible = $true

$menu = New-Object Windows.Forms.ContextMenuStrip
$null = $menu.Items.Add('Open dashboard', $null, { Open-Dashboard $null })
$null = $menu.Items.Add('Updates', $null, { Open-Dashboard 'updates' })
$null = $menu.Items.Add('Settings', $null, { Open-Dashboard 'settings' })
$null = $menu.Items.Add((New-Object Windows.Forms.ToolStripSeparator))
$null = $menu.Items.Add('Close (returns at sign-in)', $null, { $timer.Stop(); $icon.Visible = $false; [Windows.Forms.Application]::Exit() })
$icon.ContextMenuStrip = $menu
$icon.add_DoubleClick({ Open-Dashboard $null })

function Set-Icon($pct, [bool]$alert, $tip) {
    $bmp = New-MeterBitmap $pct $alert
    $h = $bmp.GetHicon()
    $icon.Icon = [Drawing.Icon]::FromHandle($h)
    $bmp.Dispose()
    if ($script:LastHandle -ne [IntPtr]::Zero) { [IoMeter.Native]::DestroyIcon($script:LastHandle) | Out-Null }
    $script:LastHandle = $h
    $icon.Text = $tip
}

function Update-Tray {
    try {
        $g = Get-Glance
        $script:Failures = 0
        if ($g.tray -and $g.tray.enabled -eq $false) {   # turned off in Settings
            $timer.Stop(); $icon.Visible = $false; [Windows.Forms.Application]::Exit(); return
        }
        $pct = if ($g.worst) { $g.worst.five_hour_pct } else { $null }
        Set-Icon $pct ([bool]($g.issues -gt 0 -or $g.update_available)) (Get-Tooltip $g)
    } catch {
        $resp = $null
        try { $resp = $_.Exception.InnerException.Response } catch { }
        if ($resp -and [int]$resp.StatusCode -eq 404) {
            # the server answers but has no tray feed: an older version after a rollback
            $timer.Stop(); $icon.Visible = $false; [Windows.Forms.Application]::Exit(); return
        }
        $script:Failures++
        if ($script:Failures -ge 2) { Update-Connection }
        Set-Icon $null $false 'Claude I/O Meter: server not reachable'
    }
}

$timer = New-Object Windows.Forms.Timer
$timer.Interval = 30000
$timer.add_Tick({ Update-Tray })
Update-Tray
$timer.Start()
[Windows.Forms.Application]::Run()

$icon.Dispose()
if ($script:LastHandle -ne [IntPtr]::Zero) { [IoMeter.Native]::DestroyIcon($script:LastHandle) | Out-Null }
if ($script:Mutex) { $script:Mutex.ReleaseMutex(); $script:Mutex.Dispose() }
