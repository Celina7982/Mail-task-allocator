$ErrorActionPreference = 'Stop'

$application = 'C:\Apps\AvemelTaskTracker'
$dataDirectory = Join-Path $application 'data'
$database = Join-Path $dataDirectory 'tracker.db'
$backupDirectory = Join-Path $dataDirectory 'backups'
$config = Join-Path $application 'config.yaml'
$runner = Join-Path $application 'deploy\run-daily-backup.cmd'
$taskName = 'AvemelTracker-DailyBackup'

if (-not (Test-Path -LiteralPath $database -PathType Leaf)) {
    throw "Production database not found at $database"
}
if (-not (Test-Path -LiteralPath $runner -PathType Leaf)) {
    throw "Backup runner not found at $runner"
}
& icacls.exe $config /grant 'NT AUTHORITY\LOCAL SERVICE:(R)' | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Could not grant LocalService read access to config.yaml.' }
if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) {
    throw "Task $taskName already exists. Inspect it before replacing anything."
}

# LocalService has no batch-logon right here. Task Scheduler's built-in
# ServiceAccount logon avoids stored credentials and network-capable identity.
& icacls.exe $dataDirectory /grant 'NT AUTHORITY\LOCAL SERVICE:(RX)' | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Could not grant LocalService traversal/read access to the data directory.' }
& icacls.exe $dataDirectory /grant 'NT AUTHORITY\LOCAL SERVICE:(OI)(IO)(R)' | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Could not grant LocalService inherited read access to data files.' }
foreach ($databaseFile in @($database, "$database-wal", "$database-shm", "$database-journal")) {
    if (Test-Path -LiteralPath $databaseFile -PathType Leaf) {
        & icacls.exe $databaseFile /grant 'NT AUTHORITY\LOCAL SERVICE:(R)' | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "Could not grant LocalService read access to $databaseFile." }
    }
}
& icacls.exe $backupDirectory /grant 'NT AUTHORITY\LOCAL SERVICE:(OI)(CI)(M)' | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Could not grant LocalService modify access to backups.' }

$commandPrompt = Join-Path $env:WINDIR 'System32\cmd.exe'
$action = New-ScheduledTaskAction -Execute $commandPrompt `
    -Argument "/d /c `"`"$runner`"`"" -WorkingDirectory $application
$trigger = New-ScheduledTaskTrigger -Daily -At '2:00 AM'
$principal = New-ScheduledTaskPrincipal -UserId 'NT AUTHORITY\LOCAL SERVICE' `
    -LogonType ServiceAccount -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
    -MultipleInstances IgnoreNew -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 15) `
    -ExecutionTimeLimit (New-TimeSpan -Hours 2) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings `
    -Description 'Verified online SQLite backup with 30-snapshot retention.' | Out-Null
Get-ScheduledTask -TaskName $taskName | Select-Object TaskName,State
