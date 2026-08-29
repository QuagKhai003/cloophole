"""Config load/save — tunables only (runtime status lives in state.py).

@context  JSON config at ~/.cloophole/config.json with sane DEFAULTS; missing
          keys fall back so old files keep working as defaults grow.
@done     DEFAULTS, load/save, get/set_ helpers.
@todo     config hot-reload (Phase 6, ADR-0004).
@limits   PURE: no process/network. Keys documented in docs/DATA_MODEL.md.
@affects  Read by daemon, fire, ui, CLI `config`. Writes config.json via paths.
"""

from __future__ import annotations

import json
from typing import Any

from . import paths

DEFAULTS: dict[str, Any] = {
    "claude_path": "claude",        # executable name or full path
    "permission_mode": "acceptEdits",  # non-interactive; headless can't confirm
    "daemon_tick_sec": 5,           # main loop cadence — snappy: picks up the hook
                                    # signal / reset / your GUI edits within ~5s
    "poll_enabled": False,          # OFF by default: the `claude -p` probe spends
                                    # your quota every interval even when you're not
                                    # limited. Opt in explicitly (`poll on`) or prefer
                                    # the zero-cost StopFailure hook. See docs/BUGS B9.
    "poll_interval_min": 30,        # gentle, but probing still costs quota
    "auto_fallback_poll": True,     # if Claude never runs our statusLine, switch the
                                    # native poll on BY OURSELVES rather than leave the
                                    # user guessing the reset. Only fires after
                                    # auto_fallback_after_min of a LIVE session with no
                                    # heartbeat, and says so in the log + window.
    "auto_fallback_after_min": 30,  # how long to wait for Claude before falling back
    "poll_max_checks": 6,           # HARD CAP. Nothing in cloophole may check forever
                                    # (owner rule). After this many checks in a row that
                                    # find no limit, the poll switches ITSELF off and
                                    # says so. The counter resets when a limit IS found
                                    # (that check was free) or when you turn poll on.
                                    # 0 would mean unbounded and is REJECTED.
    "fire_timeout_sec": 1800,       # cap a single --continue run
    "probe_timeout_sec": 60,        # cap a probe (`claude -p`) so it can NEVER block the
                                    # watch thread for long (a probe should return fast)
    "claude_process_name": "claude.exe",
    "limit_window_hours": 5,        # FALLBACK est. window if we can't read the real reset
    "probe_on_limit": True,         # when the hook fires, do ONE probe to read the REAL
                                    # reset time (you're already limited, so the call is
                                    # rejected -> cheap, not continuous polling). Off ->
                                    # show the worst-case +window estimate until a recheck.
    "recheck_after_min": 10,        # confirm the limit ~10 min after it's first detected
    "recheck_before_min": 10,       # confirm again ~10 min before the estimated reset
    "recheck_probe": False,         # may a re-check fall back to a QUOTA-SPENDING probe?
                                    # OFF: re-checks read only what Claude already
                                    # published (free). A probe made while you are still
                                    # limited is refused and costs ~nothing, but one made
                                    # after the limit lifted is a real call -- so the
                                    # default never risks it.
    "fire_on_window_reset": True,   # Also resume when the 5-HOUR QUOTA WINDOW rolls over
                                    # (not just after an actual limit hit) — but ONLY if you
                                    # queued a message. No message = nothing fires, so this
                                    # can't barge into a session you're working in.
    "auto_refetch": False,          # OFF: the statusLine feeds the reset time continuously
                                    # (every turn, zero quota) and the hook catches the limit
                                    # instantly, so the `claude -p` probe loop is redundant
                                    # and costs quota. `config auto_refetch true` to opt back
                                    # in (e.g. you run no statusLine). Capped at
                                    # probe_timeout_sec so it can't stall the watcher.
    "refetch_interval_min": 60,     # cadence of that loop (when enabled)
    "resume_mode": "inject",        # how to resume: inject (type into the open session)
                                    # | window (new visible claude --continue) | headless
}


def load() -> dict[str, Any]:
    cfg = dict(DEFAULTS)
    f = paths.config_file()
    if f.exists():
        try:
            cfg.update(json.loads(f.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, OSError):
            pass
    return cfg


def save(cfg: dict[str, Any]) -> None:
    paths.config_file().write_text(
        json.dumps(cfg, indent=2), encoding="utf-8"
    )


def get(key: str) -> Any:
    return load().get(key, DEFAULTS.get(key))


def set_(key: str, value: Any) -> dict[str, Any]:
    cfg = load()
    cfg[key] = value
    save(cfg)
    return cfg
