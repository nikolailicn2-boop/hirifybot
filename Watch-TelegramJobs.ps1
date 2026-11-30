<#
.SYNOPSIS
  Watches Windows notifications from Telegram Desktop and flags the ones that look like job postings.

.DESCRIPTION
  Polls the Windows notification database (read-only) for new toasts from Telegram,
  extracts the title/body text, scores it against job-posting keywords, and for matches:
    - prints it in the console
    - appends it to job-alerts.csv
    - pops a "Job posting detected" Windows toast (unless -NoToast)

  Requirement: in Telegram Desktop, Settings > Notifications > enable
  "Use native notifications" (Windows notifications) and keep message preview
  and sender name turned on, otherwise the toast has no text to analyze.

.EXAMPLE
  .\Watch-TelegramJobs.ps1
.EXAMPLE
  .\Watch-TelegramJobs.ps1 -Threshold 2 -IncludeExisting
#>
param(
    [int]$Threshold = 3,                 # minimum score to count as a job posting
    [int]$PollSeconds = 2,
    [string]$AppPattern = '%elegram%',   # SQL LIKE pattern on the notifying app id
    [string]$KeywordsFile = (Join-Path $PSScriptRoot 'keywords.json'),
    [string]$LogFile = (Join-Path $PSScriptRoot 'job-alerts.csv'),
    [switch]$IncludeExisting,            # also scan notifications already in Action Center
    [switch]$NoToast,
    [switch]$ShowAll                     # print every Telegram notification with its score
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'WpnDb.ps1')

# ---------- keywords ----------
$kw = Get-Content $KeywordsFile -Raw -Encoding UTF8 | ConvertFrom-Json
function Get-JobScore([string]$text) {
    $t = $text.ToLowerInvariant()
    $score = 0; $hits = New-Object System.Collections.Generic.List[string]
    # whole-word match so "hr" doesn't hit "three", "cv" doesn't hit inside other words, etc.
    $has = { param($w) $t -match ('(?<![\w''])' + [regex]::Escape($w.ToLowerInvariant()) + '(?![\w''])') }
    foreach ($w in $kw.strong) { if (& $has $w) { $score += 3; $hits.Add($w) } }
    foreach ($w in $kw.medium) { if (& $has $w) { $score += 1; $hits.Add($w) } }
    foreach ($rx in $kw.regex)  { if ($t -match $rx) { $score += 2; $hits.Add("/$rx/") } }
    foreach ($w in $kw.exclude){ if (& $has $w) { $score -= 5; $hits.Add("-$w") } }
    [pscustomobject]@{ Score = $score; Hits = ($hits -join ', ') }
}

# ---------- toast payload -> text ----------
function Get-ToastText([string]$payload) {
    try {
        [xml]$x = $payload
        $texts = @($x.SelectNodes('//text') | ForEach-Object { $_.InnerText.Trim() } | Where-Object { $_ })
        [pscustomobject]@{ Title = ($texts | Select-Object -First 1); Body = (($texts | Select-Object -Skip 1) -join "`n") }
    } catch {
        [pscustomobject]@{ Title = ''; Body = ($payload -replace '<[^>]+>', ' ').Trim() }
    }
}

# ---------- our own alert toast ----------
$psAumid = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
function Show-Alert([string]$title, [string]$body) {
    if ($NoToast) { [System.Media.SystemSounds]::Exclamation.Play(); return }
    try {
        $null = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
        $null = [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime]
        $esc = { param($s) [System.Security.SecurityElement]::Escape($s) }
        $xml = New-Object Windows.Data.Xml.Dom.XmlDocument
        $xml.LoadXml("<toast launch='tg-job-alert'><visual><binding template='ToastGeneric'><text>$(& $esc $title)</text><text>$(& $esc $body)</text></binding></visual><audio src='ms-winsoundevent:Notification.Reminder'/></toast>")
        [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($psAumid).Show(
            [Windows.UI.Notifications.ToastNotification]::new($xml))
    } catch { [System.Media.SystemSounds]::Exclamation.Play() }
}

# ---------- main loop ----------
$sqlBase = @"
SELECT n.Id AS Id, n.ArrivalTime AS ArrivalTime, n.Payload AS Payload, h.PrimaryId AS App
FROM Notification n JOIN NotificationHandler h ON h.RecordId = n.HandlerId
WHERE n.Type = 'toast' AND h.PrimaryId LIKE '$($AppPattern -replace "'", "''")'
"@

$lastId = 0
if (-not $IncludeExisting) {
    $r = [WinSqlite]::Query($WpnDbPath, "SELECT IFNULL(MAX(Id),0) AS m FROM Notification")
    $lastId = [long]$r[0]['m']
}
if (-not (Test-Path $LogFile)) {
    '"Time","Score","Chat","Message","Matched"' | Out-File $LogFile -Encoding utf8
}

Write-Host "Watching Telegram notifications (app LIKE '$AppPattern', threshold $Threshold). Ctrl+C to stop." -ForegroundColor Cyan
$warned = $false
while ($true) {
    try {
        $rows = [WinSqlite]::Query($WpnDbPath, "$sqlBase AND n.Id > $lastId ORDER BY n.Id")
    } catch {
        Write-Warning "DB read failed (will retry): $($_.Exception.Message)"; Start-Sleep $PollSeconds; continue
    }
    if (-not $warned -and $AppPattern -eq '%elegram%') {
        $h = [WinSqlite]::Query($WpnDbPath, "SELECT 1 FROM NotificationHandler WHERE PrimaryId LIKE '%elegram%' LIMIT 1")
        if ($h.Count -eq 0) {
            Write-Warning "Telegram has not sent any Windows notifications yet. In Telegram: Settings > Notifications > turn ON 'Use native notifications'."
        }
        $warned = $true
    }
    foreach ($row in $rows) {
        $lastId = [long]$row['Id']
        if ($row['Payload'] -like "*tg-job-alert*") { continue }   # our own alert toast
        $msg = Get-ToastText $row['Payload']
        $res = Get-JobScore "$($msg.Title)`n$($msg.Body)"
        $when = [DateTime]::FromFileTime([long]$row['ArrivalTime'])
        if ($ShowAll) { Write-Host ("[{0:HH:mm:ss}] score {1,2}  {2}: {3}" -f $when, $res.Score, $msg.Title, ($msg.Body -replace "\s+", ' ')) -ForegroundColor DarkGray }
        if ($res.Score -ge $Threshold) {
            Write-Host ("`n[{0:yyyy-MM-dd HH:mm:ss}] JOB POSTING (score {1}) from '{2}'" -f $when, $res.Score, $msg.Title) -ForegroundColor Green
            Write-Host $msg.Body
            Write-Host "  matched: $($res.Hits)" -ForegroundColor DarkGreen
            $q = { param($s) '"' + ("$s" -replace '"', '""') + '"' }
            ((& $q $when.ToString('s')), $res.Score, (& $q $msg.Title), (& $q $msg.Body), (& $q $res.Hits)) -join ',' |
                Out-File $LogFile -Append -Encoding utf8
            $preview = ($msg.Body -replace '\s+', ' '); if ($preview.Length -gt 120) { $preview = $preview.Substring(0, 120) + '...' }
            Show-Alert "Job posting in $($msg.Title)" $preview
        }
    }
    Start-Sleep -Seconds $PollSeconds
}
