# cloophole uninstaller — run with:
#   irm https://raw.githubusercontent.com/QuagKhai003/cloophole/main/uninstall.ps1 | iex
#
# Completely removes cloophole: the rate-limit hook AND status line (Windows + WSL,
# restoring any statusLine we displaced), our own quota-folder trust entry in
# ~/.claude.json, EVERY running process (exe + python + vbs), any legacy autostart,
# the PATH entry, the exe, and all app data (new %LOCALAPPDATA%\cloophole + legacy
# ~/.cloophole). User-project trust is left untouched.

$ErrorActionPreference = "SilentlyContinue"

$InstallDir = Join-Path $env:LOCALAPPDATA "Programs\cloophole"
$ExePath    = Join-Path $InstallDir "cloophole.exe"
$DataDir    = Join-Path $env:LOCALAPPDATA "cloophole"
$OldDataDir = Join-Path $env:USERPROFILE ".cloophole"

Write-Host "cloophole uninstaller" -ForegroundColor Cyan

# 1) remove the Claude hook while the exe still exists
if (Test-Path $ExePath) {
    try { & $ExePath hook off | Out-Null } catch {}
    Start-Sleep -Milliseconds 300
}

# 1b) strip our statusLine from EVERY WSL distro's Claude settings, DIRECTLY (no
# dependence on the exe still existing). Edits ~/.claude/settings.json via the \\wsl$
# path, keeping the user's other settings.
#
# ONLY when WSL is genuinely installed WITH a distro. Many machines have no WSL at all,
# and Windows still ships a `wsl.exe` stub that, with no distro, prints an error or
# stalls -- so we check for a real distro first and skip cleanly otherwise (never call
# wsl.exe blindly). cloophole only ever wrote WSL settings on a machine that HAD WSL.
$wsl = Get-Command wsl.exe -ErrorAction SilentlyContinue
$distros = @()
if ($wsl) {
    try {
        $distros = @((& $wsl.Source -l -q 2>$null) |
            ForEach-Object { ($_ -replace "`0", "").Trim() } | Where-Object { $_ })
    } catch {}
}
if (-not $distros) {
    Write-Host "no WSL distro - skipped WSL cleanup" -ForegroundColor DarkGray
} else {
    foreach ($d in $distros) {
        try {
            $sp = & $wsl.Source -d $d sh -c 'wslpath -w "$HOME/.claude/settings.json" 2>/dev/null'
            $sp = ($sp | Out-String).Trim()
            if ($sp -and (Test-Path $sp)) {
                $j = Get-Content $sp -Raw | ConvertFrom-Json
                $changed = $false
                # statusLine reader
                if ($j.statusLine -and ("$($j.statusLine.command)" -like '*statusline*')) {
                    $j.PSObject.Properties.Remove('statusLine'); $changed = $true
                }
                # StopFailure rate-limit hook (command contains 'limit-signal')
                if ($j.hooks -and $j.hooks.StopFailure) {
                    $kept = @($j.hooks.StopFailure | Where-Object {
                        -not ($_.hooks | Where-Object { "$($_.command)" -like '*limit-signal*' })
                    })
                    if ($kept.Count -ne @($j.hooks.StopFailure).Count) {
                        if ($kept.Count) { $j.hooks.StopFailure = $kept }
                        else { $j.hooks.PSObject.Properties.Remove('StopFailure') }
                        $changed = $true
                    }
                }
                if ($changed) {
                    [IO.File]::WriteAllText($sp, ($j | ConvertTo-Json -Depth 30))
                    $label = if ($d) { $d } else { 'default' }
                    Write-Host "removed WSL cloophole entries ($label)" -ForegroundColor Green
                }
            }
        } catch {}
    }
}

# 1c) strip our entries from the WINDOWS Claude settings DIRECTLY, without depending
# on the exe still running. Restores a statusLine we displaced (saved in
# replaced_statusline.json) and removes the StopFailure rate-limit hook.
try {
    $cfg = if ($env:CLAUDE_CONFIG_DIR) { $env:CLAUDE_CONFIG_DIR } else { Join-Path $env:USERPROFILE ".claude" }
    $sp  = Join-Path $cfg "settings.json"
    if (Test-Path $sp) {
        $j = Get-Content $sp -Raw | ConvertFrom-Json
        $changed = $false
        if ($j.statusLine -and ("$($j.statusLine.command)" -like '*statusline*')) {
            # put back whatever cloophole displaced, else just drop ours
            $prev = $null
            $rep = Join-Path $DataDir "replaced_statusline.json"
            if (Test-Path $rep) {
                try { $prev = (Get-Content $rep -Raw | ConvertFrom-Json).statusLine } catch { $prev = $null }
            }
            if ($prev) { $j.statusLine = $prev } else { $j.PSObject.Properties.Remove('statusLine') }
            $changed = $true
        }
        if ($j.hooks -and $j.hooks.StopFailure) {
            $kept = @($j.hooks.StopFailure | Where-Object {
                -not ($_.hooks | Where-Object { "$($_.command)" -like '*limit-signal*' })
            })
            if ($kept.Count -ne @($j.hooks.StopFailure).Count) {
                if ($kept.Count) { $j.hooks.StopFailure = $kept }
                else { $j.hooks.PSObject.Properties.Remove('StopFailure') }
                $changed = $true
            }
        }
        if ($changed) {
            [IO.File]::WriteAllText($sp, ($j | ConvertTo-Json -Depth 30))
            Write-Host "cleaned Windows Claude settings (statusLine/hook)" -ForegroundColor Green
        }
    }
} catch {}

# 1d) undo EXACTLY the trust flags cloophole set in ~/.claude.json. It records every
# folder it flipped from untrusted->trusted in trusted_by_us.json, so we remove those
# and nothing else -- a folder the user trusted themselves was never recorded and is
# never touched. The quota folder (ours) is always included, computed directly, so an
# older install with no manifest is still cleaned. Read the manifest BEFORE step 5
# deletes the data dir.
try {
    $cj = Join-Path $env:USERPROFILE ".claude.json"
    if (Test-Path $cj) {
        $ours = @()
        $ours += ($DataDir.Replace('','/')).TrimEnd('/') + "/quota"
        $manifest = Join-Path $DataDir "trusted_by_us.json"
        if (Test-Path $manifest) {
            try { $ours += @(Get-Content $manifest -Raw | ConvertFrom-Json) } catch {}
        }
        $doc = Get-Content $cj -Raw | ConvertFrom-Json
        if ($doc.projects) {
            $removed = 0
            foreach ($key in ($ours | Select-Object -Unique)) {
                if (-not $key) { continue }
                $hit = $doc.projects.PSObject.Properties.Name | Where-Object { $_.ToLower() -eq "$key".ToLower() }
                foreach ($h in $hit) {
                    $entry = $doc.projects.$h
                    if ($entry.PSObject.Properties.Name -contains 'hasTrustDialogAccepted') {
                        $entry.PSObject.Properties.Remove('hasTrustDialogAccepted')
                    }
                    if (@($entry.PSObject.Properties).Count -eq 0) {
                        $doc.projects.PSObject.Properties.Remove($h)
                    }
                    $removed++
                }
            }
            if ($removed -gt 0) {
                [IO.File]::WriteAllText($cj, ($doc | ConvertTo-Json -Depth 40))
                Write-Host "reverted $removed cloophole trust flag(s) in ~/.claude.json" -ForegroundColor Green
            }
        }
    }
} catch {}

# 2) kill EVERY cloophole runner (exe + python + pythonw + vbs host), not this shell
Write-Host "stopping every cloophole process..." -ForegroundColor Yellow
$runners = Get-CimInstance Win32_Process | Where-Object {
    $_.ProcessId -ne $PID -and
    $_.Name -in @('cloophole.exe', 'python.exe', 'pythonw.exe', 'wscript.exe', 'cscript.exe') -and
    $_.CommandLine -like '*cloophole*'
}
$runners | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
Start-Sleep -Milliseconds 500

# 3) remove any legacy autostart (Startup shim + scheduled task)
$startup = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup"
Get-ChildItem $startup | Where-Object { $_.Name -match "cloop" } |
    ForEach-Object { Write-Host "removed $($_.FullName)" -ForegroundColor Green; Remove-Item $_.FullName }
Get-ScheduledTask | Where-Object { $_.TaskName -match "cloop" } |
    ForEach-Object { Write-Host "removed task $($_.TaskName)" -ForegroundColor Green; Unregister-ScheduledTask -TaskName $_.TaskName -Confirm:$false }

# 4) remove the PATH entry
$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
if ($userPath -like "*$InstallDir*") {
    $parts = $userPath.Split(';') | Where-Object { $_ -and $_ -ne $InstallDir }
    [Environment]::SetEnvironmentVariable("Path", ($parts -join ';'), "User")
    Write-Host "removed from PATH." -ForegroundColor Green
}

# 5) delete the exe + ALL app data (new + legacy)
foreach ($d in @($InstallDir, $DataDir, $OldDataDir)) {
    Remove-Item -Recurse -Force $d
    if (Test-Path $d) { Write-Host "note: $d still locked; close any cloophole window and re-run." -ForegroundColor Yellow }
    else { Write-Host "removed $d" -ForegroundColor Green }
}

Write-Host ""
Write-Host "cloophole fully removed. Open a NEW terminal (this one still has the old PATH)." -ForegroundColor Cyan
