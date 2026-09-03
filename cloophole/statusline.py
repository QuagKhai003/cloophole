"""Read Claude Code's statusLine JSON to learn the REAL 5-hour reset time + usage,
zero quota, BEFORE any limit is hit (ADR-0014).

@context  Claude pipes a JSON blob to a configured statusLine command every turn; for
          Pro/Max it includes rate_limits.five_hour.{resets_at, used_percentage}. We
          register `cloophole statusline` as that command: it stores the reset/usage to
          status.json (the window reads it for a live countdown + % long before a limit)
          and prints a small status line. Public statusLine API — Claude hands us the
          data, we read no transcript/internal files (Golden Rule, like the hook).
@done     record_seen/read_seen (proof the command RAN, even when Claude sends no
          rate_limits -- without it "no status.json" had two very different causes);
          next_reset (PURE: the boundary to count down to, rolled onto the live window);
          parse + update_status (MERGE across terminals: keep the freshest account usage
          so an idle/older terminal can't pull the numbers backward) / read / render
          (UNBRANDED — shows in every project's status bar);
          install/uninstall for BOTH the Windows ~/.claude AND the default WSL distro's
          ~/.claude (via the \\wsl$ path, command runs our exe through WSL interop), so a
          WSL-only setup still gets the reset time. Never clobbers a user's statusLine
          unless install_statusline(force=True); foreign_statusline() names the squatter
          so callers can REPORT the refusal instead of printing a blind success (B20).
@todo     non-default WSL distros.
@limits   Pro/Max only; populated after the first API response while Claude runs. The
          WSL command runs our exe per turn via interop (heavier) — `hook off` removes it.
@affects  CLI `statusline` (fast path) writes status.json; gui reads it; daemon prefers
          its window_reset_at for an accurate limit reset. Shares settings_path() with
          claude_hook; _command() delegates to claude_hook.exec_command so the
          registered command runs under Git Bash OR PowerShell (B28). `__main__.cmd_hook`/`cmd_open` print statusline_installed() +
          foreign_statusline(); `hook on --force` maps to install_statusline(force=True);
          install.ps1 must NOT swallow `open`'s output (B20).
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Optional

from .paths import home


def status_file():
    return home() / "status.json"


def seen_file():
    """Proof-of-life for the statusLine command itself.

    status.json is only written when Claude's JSON carries rate_limits, so its absence
    was ambiguous: either Claude never ran us, or it ran us and sent no quota data.
    This file is written on EVERY invocation, so the two can finally be told apart."""
    return home() / "statusline_seen.json"


def record_seen(blob: Optional[str], ms: Optional[int] = None,
                tty=None) -> None:
    """Note that Claude invoked us, what shape the payload had, and how long we took.
    Records only the TOP-LEVEL KEY NAMES of the payload -- never any values -- so a
    missing rate_limits is diagnosable without copying anything out of the session.
    `tty` records what fd 0 looked like (True console / False pipe / None unknown), so
    an empty read (had_blob false) can be told apart: tty True = interactive / Claude
    gave us a console not a pipe; tty False = a pipe that carried nothing (B26)."""
    rec = {"ts": datetime.now(timezone.utc).isoformat(),
           "had_blob": bool(blob), "blob_len": len(blob or ""),
           "tty": tty, "keys": [], "had_rate_limits": False}
    if ms is not None:
        rec["ms"] = ms
    try:
        data = json.loads(blob) if blob else None
        if isinstance(data, dict):
            rec["keys"] = sorted(data.keys())[:40]
            rl = data.get("rate_limits")
            rec["had_rate_limits"] = bool(rl)
            if isinstance(rl, dict):
                rec["rate_limit_keys"] = sorted(rl.keys())[:10]
    except (json.JSONDecodeError, ValueError, TypeError):
        pass
    try:
        p = seen_file()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(rec), encoding="utf-8")
    except OSError:
        pass


def read_seen() -> Optional[dict]:
    p = seen_file()
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def parse(blob: Optional[str]) -> Optional[dict]:
    """Pull the 5h/7d reset + usage out of the statusLine JSON. None if absent."""
    if not blob:
        return None
    try:
        data = json.loads(blob)
    except (json.JSONDecodeError, ValueError, TypeError):
        return None
    rl = (data or {}).get("rate_limits") or {}
    out: dict = {}

    def _iso(epoch):
        try:
            return datetime.fromtimestamp(float(epoch), timezone.utc).isoformat()
        except (ValueError, OSError, TypeError):
            return None

    five = rl.get("five_hour") or {}
    seven = rl.get("seven_day") or {}
    if _iso(five.get("resets_at")):
        out["window_reset_at"] = _iso(five.get("resets_at"))
    if isinstance(five.get("used_percentage"), (int, float)):
        out["used_pct"] = round(float(five["used_percentage"]), 1)
    if _iso(seven.get("resets_at")):
        out["week_reset_at"] = _iso(seven.get("resets_at"))
    if isinstance(seven.get("used_percentage"), (int, float)):
        out["used_pct_7d"] = round(float(seven["used_percentage"]), 1)
    return out or None


def write_status(info: dict) -> None:
    import os
    info = dict(info)
    info["ts"] = datetime.now(timezone.utc).isoformat()
    p = status_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + f".{os.getpid()}.tmp")  # atomic + concurrency-safe
    tmp.write_text(json.dumps(info), encoding="utf-8")
    try:
        os.replace(tmp, p)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass


def _dt(iso: Optional[str]) -> Optional[datetime]:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso)
    except (ValueError, TypeError):
        return None


def update_status(info: dict) -> None:
    """Merge a statusLine sample into status.json, keeping the FRESHEST account usage
    across all open terminals. Many terminals write the same file; an idle/older one
    must not pull the numbers backward:
      - drop a sample whose 5h window already passed (stale) when we hold a live one;
      - an OLDER window than the one we hold is ignored; a NEWER window is adopted;
      - within the SAME window, keep the HIGHER used% (usage only rises until reset)."""
    now = datetime.now(timezone.utc)
    cur = read_status() or {}
    nr, cr = _dt(info.get("window_reset_at")), _dt(cur.get("window_reset_at"))
    cur_live = cr is not None and cr > now

    if nr is None:                       # sample carries no reset of its own
        if cur_live and info.get("used_pct", -1) > cur.get("used_pct", -1):
            cur["used_pct"] = info["used_pct"]
            if "used_pct_7d" in info:
                cur["used_pct_7d"] = info["used_pct_7d"]
            write_status(cur)
        elif not cur:
            write_status(info)
        return

    if nr <= now and cur_live:           # this sample's window already reset -> stale
        return
    if cur_live:
        if nr < cr:                      # older window than ours -> ignore
            return
        if nr == cr and info.get("used_pct", -1) <= cur.get("used_pct", -1):
            return                       # same window, not fresher -> keep ours
    write_status(info)                   # newer window, or no live record -> take it


def read_status() -> Optional[dict]:
    p = status_file()
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def next_reset(info: Optional[dict], now: datetime,
               hours: float = 5) -> Optional[datetime]:
    """The reset to count down to, from a status.json sample. None when Claude has
    told us nothing.

    A sample can be older than the window it describes (nobody used Claude for a
    while), so a boundary that has already passed is rolled forward whole periods --
    keeping Claude's own phase (e.g. :10 past) rather than inventing now + 5h. PURE.
    """
    if not info:
        return None
    try:
        dt = datetime.fromisoformat(info["window_reset_at"])             if info.get("window_reset_at") else None
    except (ValueError, TypeError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    if dt > now:
        return dt
    period = timedelta(hours=hours)
    k = int((now - dt).total_seconds() // period.total_seconds()) + 1
    return dt + k * period


def cwd_of(blob: Optional[str]) -> Optional[str]:
    """This session's cwd from the statusLine JSON (workspace.current_dir or cwd)."""
    if not blob:
        return None
    try:
        data = json.loads(blob)
    except (json.JSONDecodeError, ValueError, TypeError):
        return None
    ws = (data or {}).get("workspace") or {}
    return ws.get("current_dir") or data.get("cwd")


def folder_of(blob: Optional[str]) -> Optional[str]:
    """The session's folder NAME — so each terminal's status bar shows its own project."""
    cwd = cwd_of(blob)
    if not cwd:
        return None
    import os
    return os.path.basename(str(cwd).rstrip("/\\")) or str(cwd)


def _win_path(cwd: Optional[str]) -> Optional[str]:
    """A Windows path git can read: pass through 'C:\\…', convert '/mnt/c/…' -> 'C:\\…',
    None for a pure-Linux path (Windows git can't reach it)."""
    if not cwd:
        return None
    import re
    if re.match(r"^[a-zA-Z]:[\\/]", cwd):
        return cwd
    m = re.match(r"^/mnt/([a-zA-Z])/(.*)$", cwd)
    if m:
        return f"{m.group(1).upper()}:\\" + m.group(2).replace("/", "\\")
    return None


def git_info(cwd: Optional[str]) -> Optional[str]:
    """'<branch>' or '<branch>*' (dirty working tree) for the repo at cwd, or None if
    not a git repo / git missing. Short timeouts — runs on every status render."""
    wp = _win_path(cwd)
    if not wp:
        return None
    from . import subproc
    try:
        b = subproc.run(["git", "-C", wp, "rev-parse", "--abbrev-ref", "HEAD"],
                        capture_output=True, text=True, timeout=3)
        if b.returncode != 0 or not (b.stdout or "").strip():
            return None
        branch = b.stdout.strip()
        s = subproc.run(["git", "-C", wp, "status", "--porcelain"],
                        capture_output=True, text=True, timeout=3)
        dirty = bool((s.stdout or "").strip()) if s.returncode == 0 else False
        return branch + ("*" if dirty else "")
    except Exception:
        return None


def render(info: Optional[dict], folder: Optional[str] = None,
           git: Optional[str] = None) -> str:
    """The one-line status Claude shows: '<folder> (<branch>*) · 5h N% · resets H:MM'.
    UNBRANDED. Any part is omitted when absent."""
    head = folder or ""
    if git:
        head = f"{head} ({git})" if head else f"({git})"
    parts = []
    if info:
        if "used_pct" in info:
            parts.append(f"5h {info['used_pct']:.0f}%")
        rt = info.get("window_reset_at")
        if rt:
            try:
                dt = datetime.fromisoformat(rt).astimezone()
                parts.append("resets " + dt.strftime("%I:%M %p").lstrip("0"))
            except ValueError:
                pass
    usage = " · ".join(parts)
    if head and usage:
        return f"{head} · {usage}"
    return head or usage


# ---- settings.json registration (shares claude_hook.settings_path) ----------

def _command() -> str:
    # Shell-agnostic so PowerShell (Claude's shell when Git Bash is absent) actually
    # runs it -- the old quoted-first form never executed there (B28).
    from . import claude_hook
    return claude_hook.exec_command("statusline")


def _sl_command(data: dict) -> str:
    """The statusLine command recorded in a settings dict. Tolerates the plain-string
    shape some users write ("statusLine": "cmd") — the dict-only read used to raise
    AttributeError, which `open` swallowed and reported as success."""
    sl = data.get("statusLine")
    if isinstance(sl, dict):
        return sl.get("command") or ""
    if isinstance(sl, str):
        return sl
    return ""


def statusline_installed() -> bool:
    from . import claude_hook
    return "statusline" in _sl_command(claude_hook._load(claude_hook.settings_path()))


def foreign_statusline() -> Optional[str]:
    """The user's OWN statusLine command occupying the slot, or None if it is free or
    already ours. This is the reason install_statusline() refuses — callers must be
    able to SAY so instead of printing a blind success."""
    from . import claude_hook
    cmd = _sl_command(claude_hook._load(claude_hook.settings_path()))
    return cmd if cmd and "statusline" not in cmd else None


def replaced_file():
    """Where we remember the statusLine we displaced, so `hook off` can put it back."""
    return home() / "replaced_statusline.json"


def install_statusline(force: bool = True) -> bool:
    """Register our statusLine command, TAKING the slot by default (owner decision,
    ADR-0015): a foreign statusLine means cloophole never learns the real reset time,
    and silently deferring to it was the whole of B20. The displaced command is saved
    to replaced_file() and restored by uninstall_statusline(). Pass force=False for
    the old never-clobber behaviour."""
    from . import claude_hook
    p = claude_hook.settings_path()
    data = claude_hook._load(p)
    prev = foreign_statusline()
    if prev and not force:
        return False
    if prev:
        try:
            replaced_file().write_text(json.dumps({"statusLine": data.get("statusLine")}),
                                       encoding="utf-8")
        except OSError:
            pass
    data["statusLine"] = {"type": "command", "command": _command(), "padding": 0}
    claude_hook._save(p, data)
    return True


def uninstall_statusline() -> bool:
    """Remove ours and put back whatever we displaced, if anything."""
    from . import claude_hook
    p = claude_hook.settings_path()
    if not p.exists():
        return False
    data = claude_hook._load(p)
    if "statusline" not in _sl_command(data):
        return False
    prev = None
    f = replaced_file()
    if f.exists():
        try:
            prev = (json.loads(f.read_text(encoding="utf-8")) or {}).get("statusLine")
        except (json.JSONDecodeError, OSError):
            prev = None
    if prev:
        data["statusLine"] = prev
    else:
        data.pop("statusLine", None)
    claude_hook._save(p, data)
    try:
        f.unlink()
    except OSError:
        pass
    return True


# ---- WSL Claude: its settings live INSIDE the distro, and it can't run a Windows
# exe path directly. We write the distro's ~/.claude/settings.json (reachable from
# Windows via the \\wsl$ path) with a command that runs OUR exe through WSL interop
# (/mnt/c/...), feeding the SAME shared status.json. So a WSL-only setup still gets
# the real reset time. ---------------------------------------------------------

from pathlib import Path
import sys


def _wsl_settings_path() -> Optional[Path]:
    """Windows path to the default WSL distro's ~/.claude/settings.json, or None."""
    from . import wsl
    out = wsl.bash('wslpath -w "$HOME/.claude" 2>/dev/null')
    if not out or not out.strip():
        return None
    return Path(out.strip()) / "settings.json"


def _wsl_command() -> Optional[str]:
    """The statusLine command for WSL: our Windows exe via its /mnt path + statusline.
    Only meaningful in the frozen exe (dev installs have no shippable command)."""
    if not getattr(sys, "frozen", False):
        return None
    from . import wsl
    out = wsl.bash(f'wslpath -u "{sys.executable}" 2>/dev/null')
    if not out or not out.strip():
        return None
    return f"'{out.strip()}' statusline"


def install_statusline_wsl(force: bool = True) -> bool:
    """Register our statusLine in the default WSL distro's Claude settings. Takes the
    slot by default, same reasoning as install_statusline (ADR-0015)."""
    cmd = _wsl_command()
    if not cmd:
        return False
    p = _wsl_settings_path()
    if not p:
        return False
    from . import claude_hook
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        data = claude_hook._load(p)
        cur = _sl_command(data)
        if cur and "statusline" not in cur and not force:
            return False
        data["statusLine"] = {"type": "command", "command": cmd, "padding": 0}
        claude_hook._save(p, data)
        return True
    except OSError:
        return False


def uninstall_statusline_wsl() -> bool:
    p = _wsl_settings_path()
    if not p or not p.exists():
        return False
    from . import claude_hook
    try:
        data = claude_hook._load(p)
        sl = data.get("statusLine") or {}
        if "statusline" in (sl.get("command") or ""):
            data.pop("statusLine", None)
            claude_hook._save(p, data)
            return True
    except OSError:
        pass
    return False
