"""Diagnose the live-usage chain: is Claude actually running our statusLine? (B21)

@context  The real 5h reset reaches cloophole only through Claude's statusLine:
          Claude -> `cloophole statusline` -> status.json -> daemon._window_anchor.
          Registering the command is NOT enough — Claude Code silently refuses to
          execute hooks AND the statusLine when the workspace trust dialog has not
          been accepted, or when `disableAllHooks` is set. Both refusals happen
          before our process is spawned, so cloophole sees only silence: no
          status.json, and the daemon falls back to its own 5h grid with no way for
          the user to tell. This module turns that silence into a verdict.
@done     checks() -> ordered list of Check(ok, label, detail, fix); report() renders
          them. Pure-ish: reads OUR status.json and the settings.json we already
          write; infers the Claude-side gate from the symptom.
@todo     surface the same verdict in the GUI status card.
@limits   GOLDEN RULE: reads no Claude transcript/session/internal state. Trust is
          INFERRED from our own missing status.json, never read from ~/.claude.json.
          Reads only CONFIG we are already part of: the settings.json we write, and
          the admin policy file/registry key that can override it.
@affects  CLI `doctor` (__main__.cmd_doctor). Reads statusline.read_status() +
          statusline.statusline_installed()/foreign_statusline(), claude_hook, and
          daemon.detect_sessions -- the trust question is about the folders CLAUDE is
          running in, never about doctor's own cwd (B23).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

STALE_MIN = 30          # a live Claude writes status.json every turn

# Claude Code 2.1.x reads admin policy from either of these (its own error string:
# "SOFTWARE/Policies/ClaudeCode registry key or C:/Program Files/ClaudeCode/
# managed-settings.json"). When policy is in force, Claude swaps OUR statusLine for
# the policy's own -- ours is not warned about, it is simply never looked at.
POLICY_FILE = r"C:\Program Files\ClaudeCode\managed-settings.json"
POLICY_KEY = r"SOFTWARE\Policies\ClaudeCode"


@dataclass
class Check:
    ok: Optional[bool]  # True pass, False fail, None = informational
    label: str
    detail: str = ""
    fix: str = ""


def _age_min(iso: Optional[str]) -> Optional[float]:
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso)
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt).total_seconds() / 60.0


def _policy() -> tuple[Optional[dict], str]:
    """Admin policy settings: (data, where). None = no policy present; {} = present
    but empty/unreadable, which we still surface because it proves a policy exists."""
    import json
    from pathlib import Path
    f = Path(POLICY_FILE)
    if f.exists():
        try:
            return json.loads(f.read_text(encoding="utf-8")), POLICY_FILE
        except (json.JSONDecodeError, OSError):
            return {}, POLICY_FILE
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, POLICY_KEY) as k:
            out = {}
            for i in range(winreg.QueryInfoKey(k)[1]):
                name, val, _ = winreg.EnumValue(k, i)
                out[name] = val
            return out, "HKLM\\" + POLICY_KEY
    except (OSError, ImportError, ValueError):
        return None, ""


def checks() -> list[Check]:
    from . import claude_hook, statusline
    out: list[Check] = []

    p = claude_hook.settings_path()
    data = claude_hook._load(p)
    out.append(Check(None, "claude settings", str(p)))

    # 1. Is our statusLine command registered at all?
    foreign = statusline.foreign_statusline()
    if statusline.statusline_installed():
        out.append(Check(True, "statusLine registered", "cloophole"))
    elif foreign:
        out.append(Check(False, "statusLine registered", f"taken by: {foreign}",
                         "cloophole hook on --force"))
    else:
        out.append(Check(False, "statusLine registered", "absent",
                         "cloophole hook on"))

    # 2. disableAllHooks kills hooks AND the statusLine (Claude Code 2.1.x).
    if data.get("disableAllHooks") is True:
        out.append(Check(False, "disableAllHooks", "true - Claude then IGNORES your "
                         "statusLine entirely (it reads the admin policy's instead)",
                         'remove "disableAllHooks" from ' + str(p)))
    else:
        out.append(Check(True, "disableAllHooks", "not set"))

    # 3. Admin policy silently WINS over our registration (Claude's m_e()).
    pol, where = _policy()
    if pol is None:
        out.append(Check(True, "admin policy", "none"))
    elif not pol:
        out.append(Check(None, "admin policy", f"{where} (present, unreadable)"))
    else:
        bad = [k for k in ("disableAllHooks", "allowManagedHooksOnly") if pol.get(k)]
        if bad or "statusLine" in pol:
            out.append(Check(False, "admin policy",
                             f"{where} sets {', '.join(bad + (['statusLine'] if 'statusLine' in pol else []))}"
                             " - Claude uses the POLICY statusLine, not ours",
                             "an administrator controls this file/key"))
        else:
            out.append(Check(True, "admin policy", f"{where} (nothing that blocks us)"))

    # 4. Is the limit hook there too? (same trust gate applies to it)
    out.append(Check(claude_hook.hook_installed(), "limit hook registered",
                     "StopFailure/rate_limit",
                     "" if claude_hook.hook_installed() else "cloophole hook on"))

    # 4b. Are the folders CLAUDE is actually running in trusted? Checking our own
    # cwd was wrong: doctor is typically run from whatever directory the terminal
    # happens to sit in, which is not where any session lives.
    trust = None
    try:
        from . import trust
    except Exception:
        trust = None
    live_dirs = []
    try:
        from . import config as _config, daemon as _daemon
        _, cwds = _daemon.detect_sessions(_config.load())
        live_dirs = [c for c in cwds if c]
    except Exception:
        live_dirs = []

    if trust is None:
        out.append(Check(None, "session folders", "unknown"))
    elif not live_dirs:
        out.append(Check(None, "session folders",
                         "no live Claude session detected - open one and re-run"))
    else:
        bad, home, ok = [], [], []
        for d in live_dirs:
            if trust.is_home(d):
                home.append(d)
            elif trust.trusted(d):
                ok.append(d)
            else:
                bad.append(d)
        if home:
            out.append(Check(False, "session folders",
                             "HOME folder: " + ", ".join(trust.path_key(d) for d in home)
                             + " - Claude never saves trust there",
                             "run Claude from a project folder instead"))
        if bad:
            out.append(Check(False, "session folders",
                             "untrusted: " + ", ".join(trust.path_key(d) for d in bad),
                             "cloophole trust      (then restart Claude there)"))
        if ok and not bad and not home:
            out.append(Check(True, "session folders",
                             "trusted: " + ", ".join(trust.path_key(d) for d in ok)))
        elif ok:
            out.append(Check(True, "  also trusted",
                             ", ".join(trust.path_key(d) for d in ok)))

    # 4c. Fallback path: with no trusted project folder, quota questions go through
    # the folder we own -- useless unless that one is trusted.
    try:
        from . import trust as _t
        from .paths import quota_dir
        qt = _t.trusted(str(quota_dir()))
    except Exception:
        qt = None
    if qt:
        out.append(Check(True, "own quota folder", "trusted (fallback available)"))
    elif qt is False:
        out.append(Check(False, "own quota folder", "not trusted yet",
                         "cloophole trust"))
    else:
        out.append(Check(None, "own quota folder", "unknown"))

    # 5. Did Claude ever RUN the command? Answered by the heartbeat, not by
    # status.json -- we write no status.json when Claude sends no rate_limits, so the
    # absence of that file used to conflate "never ran" with "ran, no quota data".
    info = statusline.read_status()
    age = _age_min((info or {}).get("ts"))
    live_reset = bool(info and info.get("window_reset_at")) and         (age is None or age <= STALE_MIN)
    seen = statusline.read_seen()
    seen_age = _age_min((seen or {}).get("ts"))
    if not seen:
        out.append(Check(False, "Claude ran our statusLine", "never",
                         "see VERDICT below"))
    else:
        detail = f"yes, {seen_age:.0f} min ago" if seen_age is not None else "yes"
        if seen.get("ms") is not None:
            detail += f" ({seen['ms']} ms)"
        out.append(Check(True, "Claude ran our statusLine", detail))
        # ... and did that payload actually carry the quota numbers?
        if seen.get("had_rate_limits"):
            out.append(Check(True, "Claude sent quota data", "rate_limits present"))
        elif live_reset:
            # One payload without rate_limits is ordinary (the first turn, say). With a
            # live reset on file the chain is fine, so this is a note, not a fault.
            out.append(Check(None, "Claude sent quota data",
                             "not in the last payload, but we hold a live reset"))
        elif not seen.get("had_blob"):
            # We were called but read NOTHING from stdin. tty tells us which side:
            tty = seen.get("tty")
            if tty is True:
                why = "Claude gave our command a console, not a piped payload"
            elif tty is False:
                why = "the pipe carried nothing (Claude sent an empty payload)"
            else:
                why = "empty stdin"
            out.append(Check(False, "Claude sent quota data",
                             f"EMPTY payload - {why} (blob_len=0)",
                             "Claude is not handing us its status JSON; see VERDICT"))
        else:
            out.append(Check(False, "Claude sent quota data",
                             "NO rate_limits in the payload; keys were: "
                             + ", ".join(seen.get("keys") or ["(none)"]),
                             "see VERDICT below"))

    # 5b. Did a sample ever reach status.json?
    if not info:
        out.append(Check(False, "reset ever recorded", "no status.json"))
    elif age is not None and age > STALE_MIN:
        out.append(Check(False, "reset ever recorded",
                         f"last sample {age:.0f} min ago (stale)"))
    else:
        out.append(Check(True, "reset ever recorded",
                         f"last sample {age:.0f} min ago" if age is not None else "yes"))

    # 6. Do we hold a real reset time, or are we guessing?
    reset = (info or {}).get("window_reset_at")
    if reset:
        out.append(Check(True, "reset time source", f"Claude (live): {reset}"))
    else:
        out.append(Check(False, "reset time source",
                         "SELF-COUNTED 5h grid - cloophole is guessing",
                         "fix the checks above"))
    return out


def verdict(cs: list[Check]) -> list[str]:
    """The one thing to actually do next."""
    by = {c.label: c for c in cs}
    ran = by.get("Claude ran our statusLine")
    reg = by.get("statusLine registered")
    pol = by.get("admin policy")
    if pol and pol.ok is False:
        return ["Admin policy overrides the statusLine on this machine:",
                f"  {pol.detail}",
                "cloophole cannot win that fight - the policy file/key decides."]
    tr = by.get("session folders")
    if tr and tr.ok is False:
        if "HOME folder" in tr.detail:
            return [
                "Claude is running in a HOME folder, and Claude NEVER saves trust for",
                "one -- for security, by its own design. No `trust` command can change",
                "that. Fix: run Claude from a project folder instead, then accept its",
                "trust prompt once.",
            ]
        return ["Claude is running in a folder it does not trust, so it refuses to run",
                f"our statusLine there.  {tr.detail}",
                "Fix:  cloophole trust      then restart Claude Code in that folder."]
    if reg and reg.ok is False:
        return [f"Register it first:  {reg.fix}", "Then restart Claude Code."]
    src = by.get("reset time source")
    rec = by.get("reset ever recorded")
    # Both must hold: a Claude-sourced reset AND a sample that is actually current. A
    # future reset from a three-hour-old sample means Claude stopped reporting.
    if src and src.ok is True and rec and rec.ok is True:
        return ["Live usage chain is healthy - cloophole is using Claude's real reset."]
    quota = by.get("Claude sent quota data")
    if ran and ran.ok is True and quota and quota.ok is False:
        return [
            "Claude IS running our status line -- so trust, registration and restart",
            "are all fine. What it sends carries no rate_limits, which is where the",
            "reset time lives, so there is nothing for us to read.",
            "That happens when the account is not on a plan that reports usage limits",
            "(Pro/Max do), or the Claude Code build predates it. Payload keys seen:",
            f"  {quota.detail.split('keys were: ')[-1]}",
            "Meanwhile cloophole still resumes on time if you set the reset yourself:",
            "  the window's 'fetch reset time' control, or  cloophole arm \"10pm\".",
            "",
            "Independent of all this, cloophole can get the reset WITHOUT Claude ever",
            "running our command -- it asks Claude itself, from a folder we own:",
            "    cloophole poll on        (checks every 30 min)",
            "It costs a little quota per check while you are NOT limited, which is why",
            "it is off by default; a check made while you ARE limited is refused before",
            "any tokens are used, so the one that matters is effectively free.",
        ]
    if ran and ran.ok is False and tr and tr.ok is True:
        return [
            "Every folder Claude is open in IS trusted, yet the status line has never",
            "run. That leaves one cause: those sessions started BEFORE the status line",
            "was registered, and Claude only reads its settings at startup.",
            "Fix: quit one of those Claude sessions, start a fresh one in the same",
            "folder, and send it any message. Then run doctor again.",
            "",
            "Independent of all this, cloophole can get the reset WITHOUT Claude ever",
            "running our command -- it asks Claude itself, from a folder we own:",
            "    cloophole poll on        (checks every 30 min)",
            "It costs a little quota per check while you are NOT limited, which is why",
            "it is off by default; a check made while you ARE limited is refused before",
            "any tokens are used, so the one that matters is effectively free.",
        ]
    if ran and ran.ok is False:
        return [
            "The command IS registered but Claude has never executed it. Claude Code",
            "skips hooks and the statusLine BEFORE spawning them when:",
            "  1. the workspace trust dialog was not accepted for that folder",
            '     -> Claude: \"Status line command skipped: workspace trust not',
            '        accepted\". Run claude in that folder and answer YES to',
            "        \"Do you trust the files in this folder?\"",
            "  2. disableAllHooks is true in settings.json (Claude then reads the",
            "     admin policy's statusLine instead of yours - silently)",
            "  3. Claude Code has not been restarted since registration",
            "     (settings are read once, at startup)",
            "  4. the folder you are IN is untrusted even though another one is -",
            "     trust is per folder, so check the folder Claude is running in",
            "Fix whichever applies, start a NEW claude session, send one message,",
            "then run `cloophole doctor` again.",
        ]
    return ["Live usage chain is healthy - cloophole is using Claude's real reset."]


def report() -> str:
    cs = checks()
    w = max(len(c.label) for c in cs)
    lines = []
    for c in cs:
        mark = "  " if c.ok is None else ("OK" if c.ok else "!!")
        lines.append(f"{mark} {c.label.ljust(w)}  {c.detail}")
        if c.fix and not c.ok:
            lines.append(f"{'  '} {' '.ljust(w)}  fix: {c.fix}")
    lines.append("")
    lines.append("VERDICT")
    lines.extend("  " + v for v in verdict(cs))
    return "\n".join(lines)
