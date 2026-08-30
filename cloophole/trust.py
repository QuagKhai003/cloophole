"""Mark a folder trusted so Claude will actually RUN our statusLine + hook (B21).

@context  Claude Code refuses to execute hooks AND the statusLine in a folder whose
          trust dialog was never accepted -- silently, before spawning anything, so
          cloophole just never hears the real reset time. Claude's own error names the
          remedy: "accept the trust dialog here once interactively, or set
          projects[<dir>].hasTrustDialogAccepted in <~/.claude.json>". We take that
          second option for the folders the user already runs Claude in.
@done     path_key / trust_dir (idempotent, atomic, backs the file up once before the
          first change) / trusted (so we never write when we don't have to) /
          ensure_quota_trusted (our own empty folder, so a machine with NO trusted
          project can still be asked about quota) / ours_file (manifest of the flips WE
          made, so the uninstaller removes exactly those and leaves the user's own).
@limits   HOME IS UNFIXABLE: Claude never persists trust for the home directory, so
          trust_dir() refuses it rather than writing a flag Claude ignores. The user
          must run Claude from a project folder.
@limits1  WINDOWS/POSIX path-literal match: Claude keys projects by the exact absolute
          path string it was launched with, so we write the same form we were given.
          Racy by nature -- Claude rewrites ~/.claude.json on its own events; we
          read-modify-write immediately and keep a .bak. SECURITY: trusting a folder
          means Claude will run hooks defined by files IN that folder, so we only ever
          trust a directory the caller names explicitly (a live session's cwd).
@limits2  This WRITES one Claude config flag. It reads no transcript, no session, no
          task state -- the Golden Rule is about learning what to resume, and that
          still comes only from the user's queue note. See ADR-0015.
@affects  `cloophole trust [dir]`; cmd_open/cmd_hook trust the live session dirs;
          doctor reports it. Reads paths.home() for the backup location.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Optional

from .paths import home


def store_path() -> Path:
    """Claude's global config file (override for tests)."""
    override = os.environ.get("CLOOPHOLE_CLAUDE_JSON")
    return Path(override) if override else Path.home() / ".claude.json"


def ours_file() -> Path:
    """Folders cloophole FLIPPED from untrusted to trusted. The uninstaller reads this
    to undo exactly those and nothing else -- a folder the user already trusted is never
    recorded (trust_dir skips it), so their own trust is never removed. Lives in home(),
    so a normal uninstall deletes it too."""
    return home() / "trusted_by_us.json"


def _record_ours(key: str) -> None:
    import json as _json
    try:
        f = ours_file()
        cur = []
        if f.exists():
            cur = _json.loads(f.read_text(encoding="utf-8")) or []
        if key not in cur:
            cur.append(key)
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(_json.dumps(cur), encoding="utf-8")
    except (OSError, _json.JSONDecodeError, ValueError, TypeError):
        pass


def path_key(d: str) -> str:
    """The exact string Claude keys a project by. Verified against a real
    ~/.claude.json: on Windows Claude stores FORWARD slashes ("C:/Users/me/proj"),
    while our PEB cwd read hands us backslashes -- writing the backslash form would
    create a second entry Claude never looks at, which is exactly the silent no-op
    class of bug this whole module exists to kill."""
    p = str(Path(d)).replace("\\", "/")
    return p.rstrip("/") or p


def _existing_key(projects: dict, key: str) -> Optional[str]:
    """Claude's own keys vary in drive-letter case ("c:/..." vs "C:/..."), so reuse an
    entry that differs only by case instead of adding a duplicate it will ignore."""
    if key in projects:
        return key
    low = key.lower()
    for k in projects:
        if isinstance(k, str) and k.lower() == low:
            return k
    return None


def _load(p: Path) -> Optional[dict]:
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (json.JSONDecodeError, OSError, UnicodeDecodeError):
        return None


def is_home(d: str) -> bool:
    """Is this the user's HOME folder? Claude never saves trust for it. Verbatim from
    Claude Code 2.1.251: "<dir> is your home directory, and for security
    home-directory trust is never saved, so running `claude` here first won't help.
    Run `claude rc` from a project directory instead." So writing the flag for home is
    pointless -- the only fix is to run Claude from a project folder."""
    try:
        return path_key(d).lower() == path_key(str(Path.home())).lower()
    except (OSError, ValueError):
        return False


def trusted(d: str) -> Optional[bool]:
    """True/False for a known folder, None when the store is missing/unreadable."""
    data = _load(store_path())
    if data is None:
        return None
    projects = data.get("projects") or {}
    k = _existing_key(projects, path_key(d))
    entry = projects.get(k) if k else None
    if not isinstance(entry, dict):
        return False
    return entry.get("hasTrustDialogAccepted") is True


def trust_dir(d: str) -> bool:
    """Mark `d` trusted. Returns True only when we actually changed the file.

    Never rewrites a file we could not parse -- clobbering Claude's project history
    would be far worse than a missing status line."""
    if is_home(d):
        return False        # Claude discards home-directory trust; writing it lies
    p = store_path()
    data = _load(p)
    if data is None:
        return False
    projects = data.setdefault("projects", {})
    key = _existing_key(projects, path_key(d)) or path_key(d)
    entry = projects.get(key)
    if not isinstance(entry, dict):
        entry = {}
    if entry.get("hasTrustDialogAccepted") is True:
        return False                      # already trusted: do not touch the file
    entry["hasTrustDialogAccepted"] = True
    projects[key] = entry

    bak = home() / "claude.json.bak"
    if not bak.exists():                  # one pre-change snapshot, kept forever
        try:
            bak.write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
        except OSError:
            pass
    tmp = p.with_name(p.name + f".{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, p)                # atomic swap; a racing Claude write may still
        _record_ours(key)                 # remember WE flipped it, for a clean uninstall
        return True                       # land after ours -- see @limits
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        return False


def ensure_quota_trusted() -> bool:
    """Trust the folder cloophole owns, so it can ask Claude about quota even when the
    user's own project folders are all untrusted. Safe by construction: the folder is
    empty and ours, so trusting it lets Claude run nothing it could not run anyway."""
    from .paths import quota_dir
    return trust_dir(str(quota_dir()))


def trust_dirs(dirs) -> list[str]:
    """Trust several folders; returns the ones we actually changed."""
    return [d for d in dict.fromkeys(dirs) if d and trust_dir(d)]
