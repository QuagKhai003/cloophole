"""The long-lived watcher: drives the state machine each tick.

@context  The loop that enforces "never fire blind": each tick reloads state,
          checks the reset clock + live gate, and only then fires.
@done     tick() (hook signal -> real reset via payload/probe/estimate; WATCHING
          poll + 1h auto-refetch; WAITING surgical rechecks + 1h refetch; ARMED),
          _do_fire (fires every live session dir, or a pinned work_dir),
          detect_sessions, claim_pid/release_pid/loop/run (single-instance watcher).
@todo     non-Windows detect (P5).
@limits   detect_sessions returns (False, []) off Windows in this build.
@affects  Reads/writes state; calls winproc.detect_all, claude_hook.read_signal
          (hook auto-detect), probe.probe (recheck), fire.resume (inject/window) or
          fire.fire (headless). _fire_dirs honors state.work_dir pin / excluded_dirs
          ticks / hook_dir fallback. CALLED BY: runner (spawns `daemon`), CLI daemon.
          Cadence = config daemon_tick_sec. Transitions documented in DATA_MODEL.

Transitions (product plan §7):
  WATCHING --limit known--> WAITING
  WAITING  --reset reached + live session--> FIRING
  WAITING  --reset reached + no session--> ARMED
  ARMED    --claude process appears--> FIRING
  FIRING   --still limited--> WAITING (re-arm with new reset)
  FIRING   --ok--> FIRED --> WATCHING
  FIRING   --error--> ERROR --> WATCHING

The live-session gate is OS process inspection only (§9.3); it cannot see what
the session is mid-task on, which is why the queue note exists.
"""

from __future__ import annotations

import sys
import time
from datetime import datetime, timedelta, timezone

from . import claude_hook, config, fire, probe, state
from .paths import log_file, pid_file


def _due_to_poll(st: state.State, cfg: dict, now: datetime,
                 live: bool = True) -> bool:
    if not cfg.get("poll_enabled"):
        return False
    if not live:
        return False        # no session to resume -> a probe can only spend quota
    if not st.last_poll:
        return True
    try:
        last = datetime.fromisoformat(st.last_poll)
    except ValueError:
        return True
    return (now - last).total_seconds() >= cfg.get("poll_interval_min", 30) * 60


def _due_to_refetch(st: state.State, cfg: dict, now: datetime) -> bool:
    """The separate 1-hour loop: catch the limit on our own (WATCHING) and refresh
    the reset time (WAITING). Distinct from poll_enabled and the surgical rechecks."""
    if not cfg.get("auto_refetch", False):   # MUST match config.py's default: a True
        return False                         # here made an older/partial config probe
                                             # every hour without the user asking
    if not st.last_poll:
        return True
    try:
        last = datetime.fromisoformat(st.last_poll)
    except (ValueError, TypeError):
        return True
    return (now - last).total_seconds() >= cfg.get("refetch_interval_min", 60) * 60


def log(msg: str) -> None:
    line = f"{datetime.now(timezone.utc).isoformat()}  {msg}"
    try:
        with log_file().open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    print(line, flush=True)


def detect_sessions(cfg: dict) -> tuple[bool, list[str]]:
    """(any live claude, cwds of every live session). Windows-first build."""
    if sys.platform == "win32":
        from . import winproc
        return winproc.detect_all(cfg["claude_process_name"])
    # Non-Windows: detection not implemented here yet (ADR-0003).
    return False, []


def session_keys(cfg: dict) -> tuple[bool, list[str]]:
    """(any live, [session keys]) across Windows claude.exe + WSL tmux panes. The
    keys are what `_fire_dirs` selects and `fire.resume` routes on (a Windows folder,
    or 'wsl:<pane>')."""
    if sys.platform != "win32":
        return detect_sessions(cfg)
    from . import sessions
    sess = sessions.list_all(cfg)
    return bool(sess), [s["key"] for s in sess]


def _fire_dirs(st: state.State, cwds: list[str]) -> list[str | None]:
    """Which directories to fire in. A pin (st.work_dir) wins; otherwise every
    live session's dir ("fire in all selected terminals"); else inherit cwd."""
    if st.work_dir:
        return [st.work_dir]
    if cwds:
        excluded = set(st.excluded_dirs or [])
        selected = [d for d in cwds if d not in excluded]
        return selected  # may be [] if the user un-ticked every live session
    if st.hook_dir:  # no live cwd readable -> fall back to where the limit hit
        return [st.hook_dir]
    return [None]


def _iso(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s)
    except (ValueError, TypeError):
        return None


_STALE_GRACE_MIN = 15   # a normal 5h rollover looks 'past' only until your next Claude
                        # turn refreshes it; beyond this it means you're weekly-blocked


def _effective_reset(info: dict, now: datetime) -> Optional[datetime]:
    """The next reset that unblocks you: the 5h window while it's ahead OR only just
    passed (a normal rollover we still fire on). Only if it's stale by more than the
    grace — i.e. no new 5h window can start because you're WEEKLY-blocked — do we fall
    back to week_reset_at."""
    win = _iso(info.get("window_reset_at"))
    if win and win > now - timedelta(minutes=_STALE_GRACE_MIN):
        return win
    wk = _iso(info.get("week_reset_at"))
    if wk and wk > now:
        return wk
    return None


def _grid_next(anchor: datetime, now: datetime, period: timedelta,
               grace: timedelta) -> datetime:
    """The next 5h boundary on Claude's OWN grid: the smallest `anchor + k*period`
    that is still ahead of `now - grace`. `anchor` is a real reset time from the
    statusLine (Claude's truth); this preserves its exact phase (e.g. :10 past) and
    just rolls a stale/old capture forward onto the current window — so we always land
    on Claude's real reset (5:10), never a drifted `now + 5h`."""
    thresh = now - grace
    if anchor > thresh:
        return anchor
    p = period.total_seconds()
    k = int((thresh - anchor).total_seconds() // p) + 1
    return anchor + timedelta(seconds=k * p)


def _window_anchor(st: state.State) -> Optional[datetime]:
    """Claude's real 5h reset to phase our grid on: the statusLine's window_reset_at if
    we have it (Claude's truth), else the reset we're already tracking. The statusLine
    value is trusted for PHASE even when stale — _grid_next rolls it to the live window."""
    try:
        from . import statusline
        info = statusline.read_status() or {}
    except Exception:
        info = {}
    return _iso(info.get("window_reset_at")) or _iso(st.window_at)


def _track_window(st: state.State, now: datetime, cfg: dict) -> bool:
    """Keep window_at pinned to Claude's real next 5h reset (from the statusLine),
    projected onto the 5h grid so a stale capture still resolves to the live window.
    Returns True if we changed the target (a write is needed)."""
    period = timedelta(hours=cfg.get("limit_window_hours", 5))
    grace = timedelta(minutes=_STALE_GRACE_MIN)
    anchor = _window_anchor(st)
    if anchor is None:
        # no 5h info at all: fall back to the weekly reset if we're weekly-blocked
        try:
            from . import statusline
            wk = _iso((statusline.read_status() or {}).get("week_reset_at"))
        except Exception:
            wk = None
        if wk and wk > now and st.window_at != wk.isoformat() \
                and st.fired_window_at != wk.isoformat():
            st.window_at = wk.isoformat()
            return True
        return False
    target = _grid_next(anchor, now, period, grace)
    if st.fired_window_at and target == _iso(st.fired_window_at):
        target = target + period   # already fired this boundary -> aim at the next
    if st.window_at == target.isoformat() and st.reset_source == "claude":
        return False
    st.window_at = target.isoformat()
    st.reset_source = "claude"
    return True


_no_targets_warned = False   # so an un-ticked reset doesn't spam the log every tick


def _do_fire(st: state.State, cfg: dict, cwds: list[str]) -> None:
    global _no_targets_warned
    dirs = _fire_dirs(st, cwds)
    if not dirs:
        # Nothing ticked. Stay armed (tick a session and the next tick fires) but do NOT
        # log or write state every tick — that spammed cloophole.log and rewrote state
        # every 5s forever.
        if not _no_targets_warned:
            log("nothing ticked to resume - staying armed; tick a session and it fires")
            _no_targets_warned = True
        return
    _no_targets_warned = False
    st.phase = state.FIRING
    state.save_runtime(st)
    log(f"FIRING in {len(dirs)} dir(s): {dirs}")

    last_error = None
    relimit_text = None
    fired_ok = False
    mode = cfg.get("resume_mode", "inject")
    if mode != "headless":
        # inject (type into the open session) or window (new visible window). The
        # re-check probes already confirmed the reset, so we don't need headless
        # still_limited detection here.
        for d in dirs:
            note = state.note_for(st, d)
            if not (note and note.strip()):
                # Auto-fire ONLY when a message is typed for this session — no blank
                # fallback, so a ticked-but-empty session is never resumed on its own.
                log(f"  skip {d or '(cwd)'}: no message typed")
                continue
            err = fire.resume(d, note, cfg)
            if err:
                last_error = err
                log(f"  ERROR in {d or '(cwd)'}: {err}")
            else:
                fired_ok = True
                log(f"  resumed ({mode}) {d or '(cwd)'} note={note!r}")
    else:
        for d in dirs:
            note = state.note_for(st, d)
            if not (note and note.strip()):
                log(f"  skip {d or '(cwd)'}: no message typed")
                continue
            res = fire.fire(d, note, cfg)
            if res.error:
                last_error = res.error
                log(f"  ERROR in {d or '(cwd)'}: {res.error}")
            elif res.still_limited:
                relimit_text = res.new_reset_text
                log(f"  still limited in {d or '(cwd)'}")
            else:
                fired_ok = True
                log(f"  fired {d or '(cwd)'} rc={res.returncode}")

    # Any dir still limited -> the reset didn't really land; re-arm.
    if relimit_text:
        from .reset_parser import parse_reset
        dt = parse_reset(relimit_text)
        st.reset_at = dt.isoformat() if dt else st.reset_at
        st.phase = state.WAITING
        log(f"re-armed for {st.reset_at}")
        state.save_runtime(st)
        return

    if fired_ok:
        # Mark the reset we just fired for (from either path — the hook's reset_at or the
        # window's window_at) so the OTHER path can't double-fire it, and aim window_at at
        # the next ~5h window so it keeps firing every reset even if the statusLine idles.
        fired_at = st.reset_at or st.window_at
        now = datetime.now(timezone.utc)
        st.last_fired = now.isoformat()
        st.last_error = None
        st.reset_at = None
        st.limit_text = None
        st.hook_dir = None
        st.manual_reset = False
        st.recheck_at = []
        if fired_at:
            st.fired_window_at = fired_at
            # Aim the next window at Claude's real NEXT 5h reset, on its own grid:
            # anchor on the statusLine reset (its true phase, e.g. :10 past) and roll
            # forward to the first boundary that's still ahead. This lands on the actual
            # reset (5:10), not a drifted `now + 5h`. Rolling to a FUTURE boundary also
            # kills the catch-up storm: `fired_at + 5h` could sit in the past and refire
            # every tick; a future grid boundary fires exactly once.
            period = timedelta(hours=cfg.get("limit_window_hours", 5))
            grace = timedelta(minutes=_STALE_GRACE_MIN)
            # NEVER invent a window. `or now` used to make the next target `now + 5h`
            # whenever Claude had told us nothing -- a number that looks authoritative
            # and is simply wrong (owner: "never make up 5 hours"). With no real anchor
            # we clear the target and wait for the statusLine to hand us the truth.
            anchor = _window_anchor(st) or _iso(fired_at)
            if anchor is None:
                st.window_at = None
                st.reset_source = None
                log("fired -> next window UNKNOWN (no reset from Claude yet)")
            else:
                target = _grid_next(anchor, now, period, grace)
                if target == _iso(fired_at):   # never re-aim at the one we just fired
                    target = target + period
                st.window_at = target.isoformat()
                st.reset_source = "claude"
                log(f"fired -> next window ~{st.window_at}")
        else:
            log("fired -> next window UNKNOWN (no reset from Claude yet)")
        # PERSISTENT message: kept so the SAME note fires at every reset until you change
        # the box (fired_window_at stops it repeating within one window).
    else:
        st.last_error = last_error
    st.phase = state.WATCHING
    state.save_runtime(st)


_waiting_since: Optional[datetime] = None   # in-memory: an idle tick must NOT write
                                           # state (it would fight the GUI's saves),
                                           # so the wait is tracked per-process here.


def _auto_fallback(st: state.State, cfg: dict, live: bool, now: datetime) -> bool:
    """Switch the native poll on BY OURSELVES when Claude never runs our statusLine.

    The user should not have to type a diagnostic command to find out the reset time is
    missing. If a Claude session is live and no statusLine heartbeat has EVER appeared
    after `auto_fallback_after_min`, stop waiting and start asking Claude directly
    (probe.probe, from our own trusted folder). Returns True only when it actually
    flipped -- a real transition, so the caller may save state.
    """
    global _waiting_since
    if not cfg.get("auto_fallback_poll", True):
        return False
    if cfg.get("poll_enabled"):
        # Already polling. If WE switched it on and Claude has since started reporting,
        # switch it back off: the statusLine is free and the probe is not.
        if st.auto_fallback_at:
            try:
                from . import statusline
                if statusline.read_seen():
                    from . import config as _cfg
                    _cfg.set_("poll_enabled", False)
                    st.auto_fallback_at = None
                    log("Claude is reporting again -> native quota poll OFF "
                        "(back to the free statusLine)")
                    return True
            except Exception:
                pass
        return False
    if not live:
        _waiting_since = None
        return False
    try:
        from . import statusline
        if statusline.read_seen():
            _waiting_since = None      # Claude IS running it; nothing to fall back to
            return False
    except Exception:
        return False
    if _waiting_since is None:
        _waiting_since = now
        return False
    wait = timedelta(minutes=cfg.get("auto_fallback_after_min", 30))
    if now - _waiting_since < wait:
        return False
    from . import config as _cfg
    _cfg.set_("poll_enabled", True)
    st.auto_fallback_at = now.isoformat()
    st.poll_checks = 0                       # a fresh, bounded budget
    _waiting_since = None
    log("Claude never ran our statusLine -> switching the native quota poll ON "
        f"by ourselves (every {cfg.get('poll_interval_min', 30)} min, "
        f"at most {cfg.get('poll_max_checks', 6)} checks). "
        "`cloophole poll off` to stop sooner.")
    return True


def tick(cfg: dict) -> state.State:
    """One iteration of the loop. Returns the (possibly updated) state.

    IMPORTANT: an idle tick must NOT write state. The GUI self-detects sessions and
    saves the user's intent (notes/ticks) on every change; if the daemon also wrote
    state every few seconds (for live_dirs the GUI doesn't even read) it would fight
    those saves and lose the user's edits. So we only save on a real transition.
    """
    st = state.load()
    live, cwds = session_keys(cfg)   # keys = Windows folders + WSL tmux panes
    now = datetime.now(timezone.utc)

    # Self-heal: if Claude never runs our statusLine, start asking it ourselves rather
    # than leaving the user to discover the gap with a diagnostic command.
    if _auto_fallback(st, cfg, live, now):
        state.save_runtime(st)

    # Zero-quota auto-detect: Claude's StopFailure/rate_limit hook dropped a signal.
    sig = claude_hook.read_signal()
    if sig:
        claude_hook.clear_signal()
        if st.phase in (state.WATCHING, state.ARMED, state.FIRED, state.ERROR):
            from .reset_parser import parse_reset
            limit_text = f"rate-limit hook @ {sig.get('ts')}"
            reset = None
            # 1) real reset straight from the hook payload (zero quota)
            if sig.get("reset_at"):
                try:
                    reset = datetime.fromisoformat(sig["reset_at"])
                except (ValueError, TypeError):
                    reset = None
            # 1b) the statusLine already captured the real 5h reset (zero quota)
            if reset is None:
                try:
                    from . import statusline
                    info = statusline.read_status() or {}
                    wdt = datetime.fromisoformat(info["window_reset_at"]) \
                        if info.get("window_reset_at") else None
                    if wdt and wdt > now:
                        reset = wdt
                except Exception:
                    pass
            # 2) else one probe NOW: you're limited, so the call is rejected and
            #    returns the limit message with the real reset (cheap, one-shot).
            if reset is None and cfg.get("probe_on_limit", True):
                limited, text = probe.probe(cfg)
                if limited and text:
                    dt = parse_reset(text)
                    if dt:
                        reset = dt
                        limit_text = text.strip()[:200]
            # 3) else fall back to the worst-case window estimate. This is the ONLY
            # place cloophole still guesses, and only because a limit WAS hit and a
            # countdown of "unknown" would never resume at all. It is recorded as an
            # estimate so status/doctor/the window can say so instead of presenting it
            # as Claude's word, and a recheck is queued to replace it for free.
            estimated = reset is None
            if reset is None:
                reset = now + timedelta(hours=cfg.get("limit_window_hours", 5))
            st.reset_at = reset.isoformat()
            st.reset_source = "estimate" if estimated else "claude"
            st.limit_text = limit_text
            st.hook_dir = sig.get("cwd")
            st.phase = state.WAITING
            st.last_poll = now.isoformat()  # start the 1h refetch clock from here
            # Re-checks: if we had to ESTIMATE, recheck soon to correct it; always
            # recheck near the reset (catches an early reset, e.g. a plan upgrade).
            before = reset - timedelta(minutes=cfg.get("recheck_before_min", 10))
            cands = [before]
            if estimated:
                cands.append(now + timedelta(minutes=cfg.get("recheck_after_min", 10)))
            st.recheck_at = sorted(t.isoformat() for t in cands if t > now)
            log(f"rate-limit hook -> WAITING, reset {st.reset_at} "
                f"({'estimate' if estimated else 'actual'}), dir={st.hook_dir}, "
                f"rechecks={st.recheck_at}")
            state.save_runtime(st)
            return st

    # WATCHING: the 5-HOUR QUOTA WINDOW rolling over is NOT a limit hit (nothing was
    # blocked), so we only resume then if the user actually QUEUED a message. window_at
    # tracks Claude's real reset (statusLine, gridded — see _track_window); we fire once
    # when it passes, then re-aim at the next real boundary.
    if st.phase == state.WATCHING and cfg.get("fire_on_window_reset", True):
        # Check the reset we're ALREADY tracking FIRST, then re-track — so a just-passed
        # window isn't skipped before it fires.
        wa = _iso(st.window_at)
        changed = False
        if wa and now >= wa and st.window_at != st.fired_window_at:
            queued = bool((st.queue_note or "").strip()) or bool(st.session_notes)
            if queued and live:
                state.save_runtime(st)
                log(f"window reset ({st.window_at}) + a message -> resuming")
                _do_fire(st, cfg, cwds)   # fires, then aims window_at at now + period
                return state.load()
            # no message or no live session: mark this reset fired so we don't retrigger
            # every tick (and never fire a blank). _track_window (below) then grids the
            # next window forward to the first boundary still ahead — skipping the one we
            # just marked, so a long gap while you were away can't leave a past target.
            st.fired_window_at = st.window_at
            if queued and not live:
                log("window reset, message queued, but no live session yet")
            changed = True
        if _track_window(st, now, cfg) or changed:
            state.save_runtime(st)

    # WATCHING: the idle poll AND the 1h refetch loop both probe to catch the limit
    # on our own (a backup to the hook). Either being due triggers one probe.
    if st.phase == state.WATCHING and (_due_to_poll(st, cfg, now, live)
                                       or _due_to_refetch(st, cfg, now)):
        st.last_poll = now.isoformat()
        limited, text = probe.probe(cfg)
        if limited:
            from .reset_parser import parse_reset
            dt = parse_reset(text or "")
            st.reset_at = dt.isoformat() if dt else st.reset_at
            st.limit_text = text
            st.reset_source = "claude"
            st.phase = state.WAITING
            st.poll_checks = 0          # that check was free and it worked
            log(f"idle probe: limited -> WAITING, reset {st.reset_at}")
        else:
            # HARD CAP (owner rule): nothing here may check forever. Each check that
            # finds no limit counts, and the loop switches ITSELF off at the cap.
            st.poll_checks = (st.poll_checks or 0) + 1
            cap = max(1, int(cfg.get("poll_max_checks", 6)))
            if st.poll_checks >= cap:
                from . import config as _cfg
                _cfg.set_("poll_enabled", False)
                st.poll_checks = 0
                st.auto_fallback_at = None
                log(f"idle probe: {cap} checks found no limit -> poll OFF (never runs "
                    "forever). Set the reset yourself, or `cloophole poll on` to retry.")
        state.save_runtime(st)
        return st

    if st.phase == state.WAITING:
        from .reset_parser import parse_reset
        # 1) Due surgical re-check? Probe once to confirm the limit (catches an early
        #    reset). Kept first so a cleared limit can fire in this same tick.
        #    Skipped when the user typed the reset time (their truth, no probing).
        if not st.manual_reset and st.recheck_at:
            try:
                nxt = datetime.fromisoformat(st.recheck_at[0])
            except (ValueError, TypeError):
                nxt = None
            if nxt is None or now >= nxt:
                st.recheck_at = st.recheck_at[1:]
                # FREE first: if Claude has published a real reset since we armed,
                # take it and skip the probe entirely (a probe costs quota, which is
                # exactly what the user has none of right now).
                real = None
                try:
                    from . import statusline as _sl
                    _i = _sl.read_status() or {}
                    _w = _i.get("window_reset_at")
                    real = datetime.fromisoformat(_w) if _w else None
                except Exception:
                    real = None
                if real and real > now and st.reset_source != "claude":
                    log(f"recheck: statusLine has the real reset {real.isoformat()} "
                        f"(was {st.reset_source}) -> adopting, no probe spent")
                    st.reset_at = real.isoformat()
                    st.reset_source = "claude"
                    # keep one more look shortly BEFORE the real reset, in case Claude
                    # moves it again (plan change, early reset)
                    before = real - timedelta(minutes=cfg.get("recheck_before_min", 10))
                    if before > now:
                        st.recheck_at = sorted(set(st.recheck_at) | {before.isoformat()})
                    state.save_runtime(st)
                    return st
                if not cfg.get("recheck_probe", False):
                    # Free sources had nothing new. Rather than spend quota to ask,
                    # keep what we have; the countdown still fires on schedule and the
                    # statusLine will correct it for free the moment Claude publishes.
                    log(f"recheck: nothing new for free (reset {st.reset_at}, "
                        f"{st.reset_source}); not probing (recheck_probe=off)")
                    state.save_runtime(st)
                    return st
                limited, text = probe.probe(cfg)
                if not limited:
                    log("recheck: no longer limited -> reset reached early")
                    st.reset_at = now.isoformat()  # let the reset logic below fire
                else:
                    dt = parse_reset(text or "")
                    if dt:
                        st.reset_at = dt.isoformat()  # refine the estimate
                    log(f"recheck: still limited (reset ~{st.reset_at})")
                    state.save_runtime(st)
                    return st
        # 2) Reset reached? fire / arm.
        rst = st.reset_dt()
        if rst and now >= rst:
            if live:
                _do_fire(st, cfg, cwds)
                return state.load()
            st.phase = state.ARMED
            log("reset reached, no live session -> ARMED")
            state.save_runtime(st)   # persist the WAITING -> ARMED transition
            return st
        # 3) Still waiting (reset in the future): the SEPARATE 1h refetch loop keeps
        #    the reset time fresh / catches an early reset. Not for a manual time.
        if not st.manual_reset and _due_to_refetch(st, cfg, now):
            # Bounded like every other checking loop (owner rule). Here EVERY check
            # counts, whatever it finds: "still limited" is the expected answer while
            # WAITING, so crediting it back would make this run forever.
            cap = max(1, int(cfg.get("poll_max_checks", 6)))
            st.poll_checks = (st.poll_checks or 0) + 1
            if st.poll_checks > cap:
                from . import config as _cfg
                _cfg.set_("auto_refetch", False)
                st.poll_checks = 0
                log(f"refetch: {cap} checks used -> refetch OFF (never runs forever); "
                    "the countdown still fires on the reset we already hold")
                state.save_runtime(st)
                return st
            st.last_poll = now.isoformat()
            limited, text = probe.probe(cfg)
            if not limited:
                log("refetch: no longer limited -> reset reached early")
                st.reset_at = now.isoformat()
            else:
                dt = parse_reset(text or "")
                if dt:
                    st.reset_at = dt.isoformat()
                log(f"refetch: still limited (reset ~{st.reset_at})")
            state.save_runtime(st)
            return st

    elif st.phase == state.ARMED:
        if live:
            log("live session appeared -> FIRING")
            _do_fire(st, cfg, cwds)
            return state.load()

    # Idle tick — no transition: DO NOT write state (would clobber the GUI's edits).
    return st


def _already_running() -> bool:
    """Single-instance guard: another live daemon holds the pid file.

    Makes duplicate launchers (e.g. a leftover Task Scheduler task + the Startup
    shim) harmless — the second daemon exits instead of double-firing.
    """
    if sys.platform != "win32":
        return False
    f = pid_file()
    if not f.exists():
        return False
    try:
        old = int(f.read_text().strip())
    except (ValueError, OSError):
        return False
    from . import winproc
    return old != __import__("os").getpid() and winproc.pid_alive(old)


def _owns_pid() -> bool:
    """True if this process is the one recorded in the pid file."""
    try:
        return int(pid_file().read_text().strip()) == __import__("os").getpid()
    except (ValueError, OSError):
        return False


def claim_pid() -> bool:
    """FORCE-claim the pid file — the newest daemon always wins. An older
    (new-build) daemon notices it lost ownership on its next tick and exits, so two
    daemons can never coexist and clobber each other's state."""
    pid_file().write_text(str(__import__("os").getpid()), encoding="utf-8")
    return True


def release_pid() -> None:
    if not _owns_pid():  # don't delete a newer daemon's pid file
        return
    try:
        pid_file().unlink()
    except OSError:
        pass


def loop(cfg: dict, stop: "object | None" = None) -> None:
    """Run ticks until `stop` (a threading.Event) is set, or forever.

    Does NOT manage the pid file beyond the self-heal ownership check — `run()`
    owns claiming/releasing it.
    """
    import threading
    stop = stop or threading.Event()
    interval = cfg["daemon_tick_sec"]
    while not stop.is_set():
        if sys.platform == "win32" and not _owns_pid():
            log("lost pid ownership to a newer daemon; exiting")
            return
        try:
            tick(cfg)
        except Exception as e:  # keep the loop alive
            log(f"tick error: {e!r}")
        stop.wait(interval)


def _trim_memory() -> None:
    """Shrink the long-lived watcher's footprint: collect once, freeze the
    survivors out of GC tracking (less churn), and relax thresholds so the idle
    loop barely allocates/collects."""
    import gc
    gc.collect()
    gc.freeze()
    gc.set_threshold(50_000, 500, 500)


def run() -> None:
    """The background watcher loop (foreground process; detached by `open`)."""
    cfg = config.load()
    if not claim_pid():
        log("another daemon is already running; exiting")
        return
    log(f"daemon start pid={__import__('os').getpid()} tick={cfg['daemon_tick_sec']}s")
    _trim_memory()
    try:
        loop(cfg)
    except KeyboardInterrupt:
        log("daemon stop (KeyboardInterrupt)")
    finally:
        release_pid()
