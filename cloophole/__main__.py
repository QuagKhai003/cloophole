"""cloophole CLI — desktop app window + background watcher control.

@context  The human entry point. `open` starts the background watcher and opens
          the app window (GUI); the rest report limits, queue work, inspect state.
@done     open/close/status/report/arm/queue/dir/clear/fire-now/poll/config/
          daemon/uninstall + internal _gui; main() arg dispatch.
@todo     —
@limits   open/close/uninstall are Windows-first; GUI needs a display.
@affects  Reads/writes state + config; calls runner, gui, daemon, fire.

  cloophole open                   start the watcher + open the app window
  cloophole close                  stop the watcher + close the window
  cloophole status                 show state + countdown
  cloophole doctor                 why is the reset time wrong? (live-usage chain)
  cloophole trust [dir]            let Claude run our statusLine in that folder
  cloophole use-reset              arm the countdown from Claude's own reset time
  cloophole sessions               list live Claude sessions (by folder)
  cloophole send "<text>"          type text into every live Claude session
  cloophole report "<limit text>"  parse reset time, arm -> WAITING
  cloophole queue "<note>"         set what to continue
  cloophole dir <path>             pin one dir (else fire all live sessions)
  cloophole fire-now               fire immediately (ignores gate)
  cloophole hook on|off            zero-quota limit auto-detect (Claude hook)
  cloophole poll on|off            idle quota auto-detection (opt-in; costs quota)
  cloophole arm <when>             manually arm: "5:30 PM" / "in 2h" / ISO
  cloophole clear                  back to WATCHING, drop reset/limit
  cloophole config [key [value]]   show / get / set config
  cloophole daemon                 run the watcher in the foreground
  cloophole uninstall              stop everything + remove app data
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone

from . import config, daemon, fire, state
from .reset_parser import parse_reset

# Hardcoded so `cloophole help` still works in the frozen exe (optimize=2 strips
# module docstrings, which would otherwise make help print "None").
USAGE = """cloophole — auto-resume Claude Code after the usage limit resets.

  cloophole open                   start the watcher + open the app window
  cloophole close                  stop the watcher + close the window
  cloophole status                 show state + countdown
  cloophole doctor                 why is the reset time wrong? (live-usage chain)
  cloophole trust [dir]            let Claude run our statusLine in that folder
  cloophole use-reset              arm the countdown from Claude's own reset time
  cloophole version                show the build id (verify you have the latest exe)
  cloophole sessions               list live Claude sessions (folder + terminal)
  cloophole send "<text>"          type text into every live Claude session
  cloophole report "<limit text>"  parse reset time, arm -> WAITING
  cloophole queue "<note>"         set what to continue
  cloophole dir <path>             pin one dir (else fire all live sessions)
  cloophole fire-now               fire immediately (ignores gate)
  cloophole hook on|off            zero-quota limit auto-detect (Claude hook)
  cloophole poll on|off            idle quota auto-detection (opt-in; costs quota)
  cloophole arm <when>             manually arm: "5:30 PM" / "in 2h" / ISO
  cloophole clear                  back to WATCHING, drop reset/limit
  cloophole config [key [value]]   show / get / set config
  cloophole daemon                 run the watcher in the foreground
  cloophole uninstall              stop everything + remove app data
"""


def _fmt_countdown(st: state.State) -> str:
    dt = st.reset_dt()
    if not dt:
        return ""
    secs = int((dt - datetime.now(timezone.utc)).total_seconds())
    if secs <= 0:
        return "  (reset reached)"
    h, rem = divmod(secs, 3600)
    m, _ = divmod(rem, 60)
    return f"  (in {h}h {m:02d}m)" if h else f"  (in {m}m)"


def cmd_version(_args: list[str]) -> int:
    try:
        from ._build import BUILD
    except Exception:
        BUILD = "dev"
    print(f"cloophole build {BUILD}")
    return 0


def _trust_live_dirs() -> None:
    """Trust the folders Claude is open in right now. Registration is worthless in an
    untrusted folder: Claude skips hooks AND the statusLine before spawning them, so
    the real reset time never arrives (B21). Best-effort and silent-on-failure."""
    try:
        from . import trust
        # Our OWN folder first: it is what lets cloophole ask about quota on a machine
        # where none of the user's projects are trusted. Empty and ours, so it grants
        # Claude nothing (ADR-0015).
        trust.ensure_quota_trusted()
        _, cwds = daemon.detect_sessions(config.load())
        done = trust.trust_dirs([c for c in cwds if c])
        for d in done:
            print(f"trusted {trust.path_key(d)} so Claude will run our statusLine")
    except Exception:
        pass


def cmd_use_reset(_args: list[str]) -> int:
    """Arm the countdown from the reset time Claude has already published — the CLI
    twin of the window's "Use Claude's reset time" button."""
    from . import statusline
    now = datetime.now(timezone.utc)
    info = statusline.read_status()
    dt = statusline.next_reset(info, now, config.load().get("limit_window_hours", 5))
    if not dt:
        print("Claude has not given us a reset time yet.")
        print("  its status line is not running - run `cloophole doctor` to see why.")
        return 1
    st = state.load()
    st.reset_at = dt.isoformat()
    st.reset_source = "claude"
    st.limit_text = "(from Claude)"
    st.manual_reset = False
    st.recheck_at = []
    st.phase = state.WAITING
    state.save_runtime(st)
    print(f"armed from Claude's reset: {dt.astimezone():%Y-%m-%d %I:%M %p}")
    return 0


def cmd_trust(args: list[str]) -> int:
    """Mark a folder trusted so Claude will actually RUN our statusLine and hook.
    No argument: every folder cloophole can currently see a Claude session in."""
    from . import trust
    dirs = args or []
    if not dirs:
        _, cwds = daemon.detect_sessions(config.load())
        dirs = [c for c in cwds if c]
        if not dirs:
            print("no live Claude session to trust; pass a folder: cloophole trust <dir>")
            return 1
    trust.ensure_quota_trusted()
    for d in dirs:
        if trust.is_home(d):
            print(f"cannot trust     {trust.path_key(d)} - it is your HOME folder;")
            print("                 Claude never saves home-folder trust. Run Claude "
                  "from a project folder instead.")
            continue
        state_ = trust.trusted(d)
        if state_ is None:
            print(f"cannot read Claude's config (~/.claude.json) - skipped {d}")
            continue
        if state_:
            print(f"already trusted  {trust.path_key(d)}")
        elif trust.trust_dir(d):
            print(f"TRUSTED          {trust.path_key(d)}")
        else:
            print(f"could not write  {trust.path_key(d)}")
    print("restart Claude Code in that folder for it to take effect.")
    return 0


def cmd_doctor(_args: list[str]) -> int:
    """Diagnose the live-usage chain end to end. Registering the statusLine is not
    enough: Claude skips hooks AND the statusLine when workspace trust was never
    accepted or disableAllHooks is set, so 'registered' can still mean 'never ran'."""
    from . import doctor
    print(doctor.report())
    return 0


def cmd_status(_args: list[str]) -> int:
    from . import runner
    st = state.load()
    live, _ = daemon.detect_sessions(config.load())
    watching = runner.is_gui_running()  # the window IS the watcher now
    print(f"watcher      {'running (window open)' if watching else 'stopped (open the window)'}")
    print(f"phase        {st.phase}")
    src = {"claude": "from Claude (real)", "user": "you typed it",
           "estimate": "ESTIMATE - not Claude's"}.get(st.reset_source, "")
    print(f"reset_at     {st.reset_at or '-'}{_fmt_countdown(st)}"
          + (f"  [{src}]" if st.reset_at and src else ""))
    if st.window_at:
        print(f"next window  {st.window_at}"
              + ("  [from Claude (real)]" if st.reset_source == "claude" else ""))
    elif not st.reset_at:
        print("next window  unknown - Claude has not given us a reset time yet")
    print(f"live session {'yes' if live else 'no'}")
    print(f"work_dir     {st.work_dir or '(all live sessions)'}")
    print(f"queued       {st.queue_note or '(fallback)'}")
    print(f"last_fired   {st.last_fired or 'never'}")
    if st.last_error:
        print(f"last_error   {st.last_error}")
    return 0


def cmd_report(args: list[str]) -> int:
    if not args:
        print("usage: cloophole report \"<limit message text>\"")
        return 2
    text = " ".join(args)
    dt = parse_reset(text)
    if not dt:
        print("could not parse a reset time from that text.")
        print("  report is for Claude's limit message, e.g.:")
        print('    cloophole report "resets at 5:30 PM"')
        print('  to set WHAT to continue, use:  cloophole queue "<note>"')
        return 1
    st = state.load()
    st.reset_at = dt.isoformat()
    st.reset_source = "user"      # you typed it: never overwritten by a guess
    st.limit_text = text
    st.phase = state.WAITING
    state.save_runtime(st)
    print(f"armed -> WAITING, reset at {dt.astimezone().strftime('%Y-%m-%d %H:%M %Z')}")
    return 0


def cmd_arm(args: list[str]) -> int:
    return cmd_report(args)


def cmd_queue(args: list[str]) -> int:
    st = state.load()
    if not args:
        print(st.queue_note or "(none)")
        return 0
    st.queue_note = " ".join(args)
    state.save_user(st)
    print(f"queued: {st.queue_note}")
    return 0


def cmd_send(args: list[str]) -> int:
    """Type text into every live Claude session in place (ADR-0012). For testing."""
    from . import daemon, fire
    if not args:
        print('usage: cloophole send "<text>"')
        return 2
    text = " ".join(args)
    if sys.platform != "win32":
        print("send is Windows-only")
        return 1
    from . import inject, winproc
    detail = winproc.sessions_detail(config.load()["claude_process_name"])
    if not detail:
        print("no live Claude session with a readable folder.")
        return 1
    # Print ALL diagnostics first and flush — send_text may detach our console
    # (console-input path) and silence later prints.
    for pid, cwd, term in detail:
        d = inject.diagnose(pid)
        print(f"{cwd}  [{term}]  pid={pid}")
        print(f"   chain:   {' <- '.join(d['chain'])}")
        print(f"   windows: {d['windows'] or 'NONE found in ancestry'}")
        print(f"   hwnd:    {d['hwnd']}")
    sys.stdout.flush()
    results = []
    for pid, cwd, _t in detail:
        mode = inject.send_text(pid, text)
        results.append((cwd, mode, list(inject.last_reasons)))
    sent = sum(1 for _c, mode, _r in results if mode)
    try:
        for cwd, mode, reasons in results:
            print(f"  {cwd} -> {('via ' + mode) if mode else 'FAILED'}")
            for r in reasons:
                print(f"       {r}")
        print(f"typed into {sent} session(s).")
    except OSError:
        pass
    return 0 if sent else 1


def cmd_sessions(_args: list[str]) -> int:
    """List the live Claude sessions cloophole detects (Windows + WSL tmux panes)."""
    from . import sessions
    sess = sessions.list_all(config.load())
    if not sess:
        print("no live Claude session detected.")
        return 0
    print(f"{len(sess)} live Claude session(s):")
    for s in sess:
        print(f"  - {s['folder']}   [{s['label'] or s['kind']}]   ({s.get('path', s['key'])})")
    return 0


def cmd_dir(args: list[str]) -> int:
    st = state.load()
    if not args:
        print(st.work_dir or "(claude cwd)")
        return 0
    st.work_dir = args[0]
    state.save_user(st)
    print(f"work_dir: {st.work_dir}")
    return 0


def cmd_clear(_args: list[str]) -> int:
    st = state.load()
    st.phase = state.WATCHING
    st.reset_at = None
    st.limit_text = None
    st.last_error = None
    # drop the cadence anchor too, so the next real reset from Claude re-seeds it
    # (recovers a drifted/wrong window_at without reinstalling).
    st.window_at = None
    st.fired_window_at = None
    st.reset_source = None
    state.save_runtime(st)
    print("cleared -> WATCHING (waiting for Claude's next real reset)")
    return 0


def cmd_fire_now(_args: list[str]) -> int:
    st = state.load()
    print(f"firing in {st.work_dir or '(claude cwd)'} ...")
    res = fire.fire(st.work_dir, st.queue_note)
    if res.error:
        print(f"error: {res.error}")
        return 1
    print(f"rc={res.returncode} still_limited={res.still_limited}")
    if res.stdout.strip():
        print("--- stdout ---")
        print(res.stdout.strip()[:2000])
    if not res.still_limited and res.ok:
        st.last_fired = datetime.now(timezone.utc).isoformat()
        st.phase = state.WATCHING
        st.reset_at = None
        state.save_runtime(st)
    return 0 if res.ok else 1


def cmd_poll(args: list[str]) -> int:
    if not args or args[0] not in ("on", "off"):
        print(f"idle poll is {'on' if config.get('poll_enabled') else 'off'} "
              f"(every {config.get('poll_interval_min')} min, capped at "
              f"{config.get('poll_max_checks')} checks - it never runs forever)")
        print("usage: cloophole poll on|off")
        return 0
    config.set_("poll_enabled", args[0] == "on")
    st = state.load()
    st.poll_checks = 0                       # restart the bounded budget either way
    state.save_runtime(st)
    if args[0] == "on":
        print(f"idle poll on (every {config.get('poll_interval_min')} min, "
              f"at most {config.get('poll_max_checks')} checks, then it stops itself)")
    else:
        print("idle poll off")
    return 0


def cmd_config(args: list[str]) -> int:
    if not args:
        for k, v in config.load().items():
            print(f"{k} = {v}")
        return 0
    key = args[0]
    if len(args) == 1:
        print(config.get(key))
        return 0
    raw = args[1]
    val: object = raw
    if raw.lower() in ("true", "false"):
        val = raw.lower() == "true"
    elif raw.isdigit():
        val = int(raw)
    config.set_(key, val)
    print(f"{key} = {val}")
    return 0


def cmd_daemon(_args: list[str]) -> int:
    daemon.run()
    return 0


def cmd_open(_args: list[str]) -> int:
    """Open the app window. The WINDOW is the watcher — there is no separate daemon
    process anymore (that caused races/orphans/clobbering). We still sweep any old
    daemon/window left by previous versions so only this one window runs."""
    from . import claude_hook, runner
    runner.stop_gui()
    runner.stop()       # stop any legacy daemon from an older build
    runner.kill_all()   # drop orphan/duplicate cloophole processes
    # Zero-quota auto-detect: register the rate-limit hook in Claude's settings.
    # Windows-side registration is fast — do it inline. The WSL-side equivalents each
    # spawn wsl.exe (starting the distro if cold), which used to delay the window by
    # seconds; the GUI now does those in the background once it's up.
    try:
        newly = not claude_hook.hook_installed()
        claude_hook.install_hook()
        if newly:
            print(f"auto-detect on: registered a rate-limit hook in "
                  f"{claude_hook.settings_path()}")
            print("  (costs no quota; restart Claude Code to load it; "
                  "`cloophole hook off` to remove)")
    except Exception:
        pass
    try:
        from . import statusline
        if statusline.install_statusline():
            print("live usage on: reading Claude's statusLine (real reset time + %).")
        elif not statusline.statusline_installed():
            print("note: you have a custom Claude statusLine — left it as-is:")
            print(f"    {statusline.foreign_statusline()}")
            print("  so cloophole cannot read the real reset time and falls back to")
            print("  its own 5h grid. To hand the slot over: cloophole hook on --force")
    except Exception:
        pass
    _trust_live_dirs()
    runner.launch_gui()
    print("Opening cloophole… (the window watches for the limit; keep it open).")
    # Say the health out loud here, so the one install command is the ONLY thing the
    # user has to type. Silence was how B20-B24 stayed hidden for days.
    try:
        from . import doctor
        cs = doctor.checks()
        bad = [c for c in cs if c.ok is False]
        if bad:
            print()
            print("heads up — the live reset time is not flowing yet:")
            for c in bad:
                print(f"  - {c.label}: {c.detail}")
            for line in doctor.verdict(cs):
                print("  " + line)
            print("  (`cloophole doctor` re-runs this check any time)")
    except Exception:
        pass
    return 0


def cmd_limit_signal(_args: list[str]) -> int:
    """Internal: invoked by Claude's StopFailure/rate_limit hook. Records the
    limit (reads the hook's JSON on stdin) so the daemon arms — zero quota."""
    from . import claude_hook
    claude_hook.record_signal()
    return 0


def cmd_hook(args: list[str]) -> int:
    """Register/remove the zero-quota auto-detect: the rate-limit hook AND the
    statusLine reader (real reset time + usage %)."""
    from . import claude_hook, statusline
    if args and args[0] == "on":
        force = "--force" in args[1:]
        claude_hook.install_hook()
        foreign = statusline.foreign_statusline()
        statusline.install_statusline(force=force)
        try:
            claude_hook.install_hook_wsl()
            statusline.install_statusline_wsl()
        except Exception:
            pass
        _trust_live_dirs()
        print(f"limit auto-detect hook installed -> {claude_hook.settings_path()}")
        # The statusLine is a SEPARATE registration and it can legitimately refuse.
        # Report the real outcome — printing a blind success here hid the failure and
        # left the daemon guessing the reset time instead of reading Claude's.
        if statusline.statusline_installed():
            print("statusLine reader ON"
                  + (f" (replaced your own: {foreign})" if force and foreign else ""))
        else:
            print(f"statusLine reader OFF — you already have your own statusLine:")
            print(f"    {foreign}")
            print("  cloophole will not clobber it, so it never sees the real reset")
            print("  time. Remove yours, or run:  cloophole hook on --force")
        print("  restart Claude Code to load it (settings load at startup only).")
    elif args and args[0] == "off":
        gone = claude_hook.uninstall_hook()
        gone = statusline.uninstall_statusline() or gone
        try:
            gone = claude_hook.uninstall_hook_wsl() or gone
            gone = statusline.uninstall_statusline_wsl() or gone
        except Exception:
            pass
        print("removed." if gone else "no cloophole hook/statusLine found.")
    else:
        on = claude_hook.hook_installed()
        print(f"limit auto-detect hook is {'ON' if on else 'OFF'}; "
              f"statusLine reader is {'ON' if statusline.statusline_installed() else 'OFF'}")
        print("usage: cloophole hook on|off")
    return 0


def cmd_gui(_args: list[str]) -> int:
    """Internal: run the GUI window (spawned detached by `open`)."""
    from . import gui
    gui.run()
    return 0


def cmd_close(_args: list[str]) -> int:
    """Stop the background watcher (and close the window)."""
    from . import runner
    runner.stop_gui()
    stopped = runner.stop()
    swept = runner.kill_all()  # catch orphans the pid-file stops missed
    if stopped or swept:
        print("cloophole stopped.")
    else:
        print("cloophole was not running.")
    return 0


def cmd_uninstall(_args: list[str]) -> int:
    """Stop everything, then remove app data (and legacy autostart entries)."""
    import shutil
    from . import runner
    from .paths import home
    runner.stop_gui()
    if runner.stop():
        print("stopped the running app.")
    swept = runner.kill_all()  # sweep any leftover/orphan cloophole processes
    if swept:
        print(f"stopped {swept} leftover cloophole process(es).")
    try:  # remove our statusLine reader from Claude's settings (Windows + WSL)
        from . import statusline
        removed = statusline.uninstall_statusline()
        try:
            removed = statusline.uninstall_statusline_wsl() or removed
        except Exception:
            pass
        if removed:
            print("removed the statusLine reader from Claude settings.")
    except Exception:
        pass
    try:  # remove our rate-limit hook from Claude's settings (Windows + WSL)
        from . import claude_hook
        try:
            claude_hook.uninstall_hook_wsl()
        except Exception:
            pass
        if claude_hook.uninstall_hook():
            print("removed the rate-limit hook from Claude settings.")
    except Exception:
        pass
    if sys.platform == "win32":  # clear any legacy autostart from older builds
        try:
            from . import install_win
            install_win._uninstall_shim()
            install_win._uninstall_task(quiet=True)
        except Exception:
            pass
    from pathlib import Path
    for d in {home(), Path.home() / ".cloophole"}:  # new + legacy homes
        try:
            shutil.rmtree(d)
            print(f"removed app data ({d}).")
        except FileNotFoundError:
            pass
        except OSError as e:
            print(f"note: could not remove {d}: {e}")

    if getattr(sys, "frozen", False):
        _self_remove_exe()
    else:
        print("done. To remove the package itself:  pip uninstall cloophole")
    return 0


def _self_remove_exe() -> None:
    """Frozen (.exe) uninstall: drop the PATH entry and delete the install dir.

    The running exe can't delete itself, so a detached shell removes the folder
    a moment after we exit."""
    import os
    import subprocess
    install_dir = os.path.dirname(sys.executable)
    # remove our dir from the user PATH
    try:
        ps = (
            "$d='%s';"
            "$p=[Environment]::GetEnvironmentVariable('Path','User');"
            "if($p -like \"*$d*\"){"
            "$n=($p.Split(';')|?{$_ -and $_ -ne $d}) -join ';';"
            "[Environment]::SetEnvironmentVariable('Path',$n,'User')}"
        ) % install_dir
        subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                       capture_output=True, text=True)
        print("removed from PATH.")
    except Exception:
        pass
    # Schedule deletion after this process exits. A running .exe can't delete
    # itself, so a detached shell waits, then retries rmdir up to 10x (the exe
    # file stays briefly locked after exit). cwd is forced to %TEMP% so it isn't
    # sitting inside the folder it's trying to remove.
    tmp = os.environ.get("TEMP", "C:\\Windows\\Temp")
    # %i (single) because this runs via `cmd /c`, not a .bat file.
    bat = (
        'ping 127.0.0.1 -n 3 >nul'
        ' & for /l %i in (1,1,10) do ('
        '   rmdir /s /q "{d}" 2>nul'
        '   & if not exist "{d}" exit'
        '   & ping 127.0.0.1 -n 2 >nul'
        ' )'
    ).format(d=install_dir)
    try:
        subprocess.Popen(
            ["cmd", "/c", bat],
            cwd=tmp,
            creationflags=0x00000008 | 0x08000000,  # DETACHED | NO_WINDOW
            close_fds=True,
        )
        print(f"removing {install_dir} ...")
    except Exception:
        print(f"note: delete {install_dir} manually.")
    print("done. (Open a NEW terminal - this one still has the old PATH.)")


def cmd_wsl_debug(_args: list[str]) -> int:
    """Diagnostic: print exactly what the WSL detection sees."""
    from . import winproc, wsl
    print("tmux claude_sessions:", wsl.claude_sessions())
    print("plain _claude_cwds  :", wsl._plain_claude_cwds())
    print("plain_sessions      :", wsl.plain_sessions())
    named = winproc.all_procs_named()
    wsls = [(pid, named.get(ppid, (0, ""))[1])
            for pid, (ppid, name) in named.items() if (name or "").lower() == "wsl.exe"]
    print("wsl.exe (pid,parent):", wsls)
    import base64
    sc = ("for p in $(pgrep -f claude 2>/dev/null); do echo \"$p "
          "tmux=$(grep -qz TMUX= /proc/$p/environ && echo Y || echo N) "
          "cwd=$(readlink /proc/$p/cwd)\"; done")
    b64 = base64.b64encode(sc.encode()).decode()
    p = wsl._wsl(["bash", "-c", f"echo {b64} | base64 -d | bash"], timeout=15)
    print("raw rc :", None if not p else p.returncode)
    print("raw out:", None if not p else repr(p.stdout))
    print("raw err:", None if not p else repr(p.stderr))
    return 0


COMMANDS = {
    "wsl-debug": cmd_wsl_debug,
    "open": cmd_open,
    "_gui": cmd_gui,
    "limit-signal": cmd_limit_signal,
    "hook": cmd_hook,
    "close": cmd_close,
    "status": cmd_status,
    "doctor": cmd_doctor,
    "trust": cmd_trust,
    "use-reset": cmd_use_reset,
    "version": cmd_version,
    "sessions": cmd_sessions,
    "send": cmd_send,
    "report": cmd_report,
    "arm": cmd_arm,
    "queue": cmd_queue,
    "dir": cmd_dir,
    "clear": cmd_clear,
    "fire-now": cmd_fire_now,
    "poll": cmd_poll,
    "config": cmd_config,
    "daemon": cmd_daemon,
    "uninstall": cmd_uninstall,
}


def cmd_statusline(_args: list[str]) -> int:
    """Internal: Claude's statusLine pipes its JSON here every turn. Capture the real
    5h reset time + usage (zero quota), then print a one-line status. Kept lean — runs
    very often, so it imports nothing heavy."""
    import os
    import time as _time
    _t0 = _time.time()
    from . import statusline
    # Read Claude's piped JSON ROBUSTLY. On one user's machine (B26) had_blob was
    # false: the old `sys.stdin.isatty()` guard skipped a real pipe (a frozen exe can
    # present sys.stdin as None or a mis-typed handle). Read the raw fd 0 instead --
    # it sees the pipe even when the sys.stdin object is None -- and only skip when fd 0
    # is genuinely a console, so an interactive `cloophole statusline` still can't hang.
    blob = ""
    tty = None
    try:
        try:
            tty = os.isatty(0)
        except Exception:
            tty = None
        if tty is not True:                          # raw fd: sees the pipe even when
            try:                                     # sys.stdin is None (the B26 case)
                data = os.read(0, 1 << 20)
                if data:
                    blob = data.decode("utf-8", "replace")
            except Exception:
                pass
        # Independent fallback to the stdin OBJECT, gated on ITS own tty (not fd 0's):
        # covers a redirected sys.stdin the raw fd read cannot see.
        if not blob and sys.stdin is not None:
            try:
                if not sys.stdin.isatty():
                    blob = sys.stdin.read()
            except Exception:
                pass
    except Exception:
        blob = ""
    # Proof of life FIRST, and unconditionally: if Claude sends no rate_limits we write
    # no status.json, and without this the silence looked identical to never running.
    try:
        statusline.record_seen(blob, ms=int((_time.time() - _t0) * 1000), tty=tty)
    except Exception:
        pass
    info = statusline.parse(blob)
    if info:
        try:
            statusline.update_status(info)   # merge: keep the freshest across terminals
        except Exception:
            pass
    # Display the SHARED merged usage (not this terminal's own snapshot) + this
    # session's folder & git branch/tree, in yellow (like Claude's default status line).
    folder = statusline.folder_of(blob)
    git = statusline.git_info(statusline.cwd_of(blob))
    line = statusline.render(statusline.read_status(), folder, git)
    print(f"\033[33m{line}\033[0m" if line else "")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    # Fast path FIRST (statusLine runs on every turn): skip the USAGE/dispatch overhead.
    if argv and argv[0] == "statusline":
        return cmd_statusline(argv[1:])
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0
    cmd, rest = argv[0], argv[1:]
    fn = COMMANDS.get(cmd)
    if not fn:
        print(f"unknown command: {cmd}\n")
        print(USAGE)
        return 2
    return fn(rest)


if __name__ == "__main__":
    raise SystemExit(main())
