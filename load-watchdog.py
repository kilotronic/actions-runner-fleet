#!/usr/bin/env python3
"""Pause this host's idle runners when sustained load is high; resume when it drops.

GitHub has no load-aware scheduling: among idle runners matching a job's labels
its pick is arbitrary. The one lever a host controls is whether a runner's
listener is connected — a stopped service goes *offline* and GitHub routes
elsewhere (or queues the job if nothing is free). This watchdog uses that lever:
when per-core load stays above HIGH for DEBOUNCE consecutive ticks and a runner
is idle, it stops that runner's service (offline, still *registered* — jobs queue,
never fail). When load falls below LOW it restarts the runners it paused.

It is per-host and deliberately dumb: no GitHub API, no fleet coordination. If
every matching box pauses at once, jobs simply queue until one recovers.

A small periodic timer drives it (launchd StartInterval on macOS, a systemd
--user timer on Linux) — mandatory, because a paused runner accepts no jobs, so
no job-completed hook ever fires to bring it back. Install the timer once with
`--install-timer`; thereafter it runs `--tick` every 60s.

Usage:
    ./load-watchdog.py --tick            # one evaluation (default; what the timer runs)
    ./load-watchdog.py --tick --dry-run  # evaluate and print, change nothing
    ./load-watchdog.py --status          # show load, state, and what a tick would do
    ./load-watchdog.py --hold 60         # no new jobs for up to 60 minutes; returns once every runner is offline
    ./load-watchdog.py --release         # take jobs again now
    ./load-watchdog.py --install-timer   # install + start the per-host timer (idempotent)
    ./load-watchdog.py --uninstall-timer # remove the timer

Opt out on a host: `touch ~/actions-runner/.no-load-watchdog`.
"""

import argparse
import fcntl
import importlib.util
import json
import os
import platform
import subprocess
import sys
import time
from collections import namedtuple
from datetime import UTC, datetime
from pathlib import Path

# The timer install/uninstall boilerplate is shared with the maintenance timer;
# discovery + the busy/idle process signal are shared via runner_fleet.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import runner_fleet
import runner_timers

# ── Tunables (v1 defaults; per-core load = loadavg[0] / cpu_count) ────────────

HIGH = 1.25  # pause when per-core load exceeds this (and a runner is idle)
LOW = 0.7  # resume paused runners once per-core load drops below this
DEBOUNCE = 1  # consecutive high ticks required before pausing (with TICK=60s, ~1 min)
TICK_SECONDS = 60  # timer cadence; baked into the installed launchd/systemd timer

HOLD_MAX_MINUTES = 24 * 60

# ── Paths ─────────────────────────────────────────────────────────────────────

IS_MAC = platform.system() == "Darwin"
SCRIPT_PATH = Path(__file__).resolve()
BASE_DIR = (
    Path.home() / "actions-runner"
)  # NB: no leading dot (matches .repo-path etc.)
STATE_FILE = BASE_DIR / "load-watchdog.state"
OPT_OUT_FILE = BASE_DIR / ".no-load-watchdog"
HOLD_FILE = BASE_DIR / ".hold"  # epoch second a hold ends; update-host.sh reads it too
HOLD_POLL_SECONDS = (
    1  # a busy host's runner gets its next job within seconds of the last
)
LOG_FILE = BASE_DIR / "logs" / "load-watchdog.log"

WATCHDOG_LABEL = "com.github.actions-runner.load-watchdog"  # macOS launchd label
WATCHDOG_UNIT = "github-runner-load-watchdog"  # Linux systemd unit stem

# ── Pure decision core (no I/O — unit-tested in test_load_watchdog.py) ────────

Plan = namedtuple("Plan", ["to_pause", "to_resume", "high_ticks"])


def decide(
    load,
    high_ticks,
    paused,
    idle,
    *,
    low=LOW,
    high=HIGH,
    debounce=DEBOUNCE,
    held_offline=False,
):
    """Decide what to pause/resume this tick. Pure: same inputs → same Plan.

    load        per-core load (loadavg[0] / cpu_count)
    high_ticks  consecutive prior ticks above `high` (from persisted state)
    paused      runner ids this watchdog has already paused
    idle        runner ids currently idle (running a service, not mid-job)
    held_offline  True when the lid watchdog wants this host offline (lid
                  shut, or on battery past its grace) — never resume, or
                  this watchdog undoes the lid watchdog

    Returns a Plan of runner ids to pause and resume plus the new high_ticks.
    Only runners this watchdog paused are ever resumed; only idle runners are
    ever paused.
    """
    paused, idle = set(paused), set(idle)

    if load < low:
        # Comfortable again: bring back everything we paused — unless the
        # lid watchdog is holding the host offline.
        if held_offline:
            return Plan(to_pause=[], to_resume=[], high_ticks=0)
        return Plan(to_pause=[], to_resume=sorted(paused), high_ticks=0)

    if load > high:
        high_ticks += 1
        if high_ticks >= debounce:
            return Plan(
                to_pause=sorted(idle - paused), to_resume=[], high_ticks=high_ticks
            )
        return Plan(to_pause=[], to_resume=[], high_ticks=high_ticks)

    # Dead-band (low <= load <= high): hold steady. Reset the pause debounce so
    # only *consecutive* high ticks pause; leave already-paused runners paused
    # (they return only when load truly drops below `low`).
    return Plan(to_pause=[], to_resume=[], high_ticks=0)


# ── State persistence ─────────────────────────────────────────────────────────


def load_state():
    try:
        data = json.loads(STATE_FILE.read_text())
        return int(data.get("high_ticks", 0)), list(data.get("paused", []))
    except (FileNotFoundError, json.JSONDecodeError, OSError, ValueError):
        return 0, []


def _state_key(path, key, default):
    """One key of a watchdog's state file, `default` when absent or unreadable."""
    try:
        return type(default)(json.loads(path.read_text()).get(key, default))
    except (OSError, ValueError, TypeError, AttributeError):
        return default


def save_state(high_ticks, paused, online_since=None):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    # Replaced whole: a file cut short by Ctrl-C would forget the paused runners.
    new = STATE_FILE.with_suffix(".state.new")
    new.write_text(
        json.dumps(
            {
                "high_ticks": high_ticks,
                "paused": sorted(paused),
                "online_since": online_since or {},
            }
        )
    )
    new.replace(STATE_FILE)


# ── Hold: keep this host off new jobs for maintenance ─────────────────────────


def hold_until(now=None):
    """Epoch second the current hold ends, or None. A hold always ends by itself:
    whoever set it can crash or forget, and the host must not stay out of use.
    An unreadable file is no hold, for the same reason."""
    try:
        until = float(HOLD_FILE.read_text())
    except (OSError, ValueError):
        return None
    return until if until > (time.time() if now is None else now) else None


# ── Runner discovery & idle detection (shared via runner_fleet) ───────────────


_lidwd = None


def _lid_watchdog():
    """Load lid-watchdog.py for its hold check. Lazy so the two modules do not
    import each other at load time."""
    global _lidwd
    if _lidwd is None:
        spec = importlib.util.spec_from_file_location(
            "lidwd", Path(__file__).resolve().with_name("lid-watchdog.py")
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _lidwd = mod
    return _lidwd


def _lid_watchdog_holds():
    """True iff the lid watchdog wants this host offline right now: the lid is
    shut, or the host has been on battery past its grace. False otherwise.

    A missing or unreadable lid watchdog is False (fail open: this watchdog
    keeps doing load shedding).
    """
    if not IS_MAC:
        return False
    try:
        return _lid_watchdog().holds_offline()
    except (OSError, AttributeError):
        return False


def per_core_load():
    return os.getloadavg()[0] / (os.cpu_count() or 1)


def discover_runners():
    """Return {runner_id: runner_dir} for every configured runner on this host.

    runner_id is the directory basename (e.g. "app-1") — the stable key
    that maps to the launchd label / systemd unit. Delegates to runner_fleet;
    every dir with a .runner file is included regardless of repo (this
    watchdog is per-host, not per-repo).
    """
    return {r.dir.name: r.dir for r in runner_fleet.discover_runners(base_dir=BASE_DIR)}


def runner_idle(runner_dir, workers=None):
    """True iff this runner has no Runner.Worker (i.e. is not running a job).

    Delegates to runner_fleet.is_busy — the fleet's one busy signal (process
    presence).
    """
    return not runner_fleet.is_busy(runner_dir, workers)


def idle_runners(fleet, workers, active=None, pools=False):
    """Ids of the runners in `fleet` (runner_fleet.Runner list) this watchdog may
    pause: service running, no job, and not in a label-only pool. A pool runner
    holds light jobs that wait on the heavy ones, so taking it offline under
    load would stall that line exactly when it is longest. A hold takes those
    too (`pools`): the host is about to be worked on.
    """
    active = active or service_active
    return {
        r.dir.name
        for r in fleet
        if (pools or not runner_fleet.is_pool_runner(r))
        and active(r.dir.name)
        and runner_idle(r.dir, workers)
    }


# ── Service control (launchd on macOS, systemd --user on Linux) ───────────────


def _run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, check=False).returncode


def service_active(runner_id):
    if IS_MAC:
        label = f"com.github.actions-runner.{runner_id}"
        return _run(["launchctl", "print", f"gui/{os.getuid()}/{label}"]) == 0
    return (
        _run(
            [
                "systemctl",
                "--user",
                "is-active",
                "--quiet",
                f"github-runner-{runner_id}.service",
            ]
        )
        == 0
    )


def service_manager_answers():
    """False where every runner would read as offline whatever its state: under
    su or sudo, for one, there is no user bus."""
    if IS_MAC:
        return _run(["launchctl", "print", f"gui/{os.getuid()}"]) == 0
    return _run(["systemctl", "--user", "show-environment"]) == 0


def pause_service(runner_id):
    """Stop the runner's service (offline, still registered). True on success."""
    if IS_MAC:
        label = f"com.github.actions-runner.{runner_id}"
        return _run(["launchctl", "bootout", f"gui/{os.getuid()}/{label}"]) == 0
    return (
        _run(["systemctl", "--user", "stop", f"github-runner-{runner_id}.service"]) == 0
    )


def resume_service(runner_id):
    """Restart a runner this watchdog paused. True on success."""
    if IS_MAC:
        plist = (
            Path.home()
            / "Library/LaunchAgents"
            / f"com.github.actions-runner.{runner_id}.plist"
        )
        if not plist.is_file():
            return False
        return _run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(plist)]) == 0
    return (
        _run(["systemctl", "--user", "start", f"github-runner-{runner_id}.service"])
        == 0
    )


# ── Logging ───────────────────────────────────────────────────────────────────


def log(msg):
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("a") as f:
        f.write(f"[{datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ}] {msg}\n")


# ── Tick ──────────────────────────────────────────────────────────────────────


def plan_now():
    """(load, high_ticks, paused, online_since, {id: dir}, idle ids, Plan) for
    this moment."""
    load = per_core_load()
    high_ticks, paused = load_state()
    paused, online_since = runner_fleet.drop_online_again(
        paused,
        _state_key(STATE_FILE, "online_since", {}),
        {rid for rid in paused if service_active(rid)},
        time.time(),
    )
    fleet = runner_fleet.discover_runners(base_dir=BASE_DIR)
    runners = {r.dir.name: r.dir for r in fleet}
    held = hold_until() is not None
    idle = idle_runners(fleet, runner_fleet.worker_cmdlines(), pools=held)
    if held:
        plan = Plan(to_pause=sorted(idle), to_resume=[], high_ticks=0)
    else:
        lid_holds = _lid_watchdog_holds()
        plan = decide(load, high_ticks, paused, idle, held_offline=lid_holds)
        if not lid_holds:
            # Only a hold takes a pool offline, so load must not keep it there.
            pools = {r.dir.name for r in fleet if runner_fleet.is_pool_runner(r)}
            back = set(plan.to_resume) | (pools & set(paused))
            plan = plan._replace(to_resume=sorted(back))
    return load, high_ticks, paused, online_since, runners, idle, plan


def tick(dry_run=False):
    if OPT_OUT_FILE.exists():
        return
    # One tick at a time: --hold ticks beside the timer, and a tick that saved an
    # older list of paused runners would leave one offline for good.
    BASE_DIR.mkdir(parents=True, exist_ok=True)
    with (BASE_DIR / ".load-watchdog.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _tick(dry_run)


def _tick(dry_run):
    load, high_ticks, paused, online_since, runners, idle, plan = plan_now()

    if dry_run:
        print(
            f"per-core load={load:.2f} high_ticks={high_ticks} paused={sorted(paused)}"
        )
        print(f"idle={sorted(idle)}")
        print(
            f"plan: pause={plan.to_pause} resume={plan.to_resume} high_ticks→{plan.high_ticks}"
        )
        return

    done_pause, done_resume = [], []
    new_paused = set(paused)
    # One the lid watchdog lists is stopped too, but stays its own to bring back:
    # in both lists, one of the two would go on listing it while it is online.
    lid_paused = _state_key(BASE_DIR / "lid-watchdog.state", "paused", [])
    for rid in plan.to_pause:
        # Re-check idle (fresh ps) immediately before stopping, to shrink the
        # window where a job was assigned between the scan above and the stop.
        if rid not in runners or not runner_idle(runners[rid]):
            continue
        # Recorded before the stop, and whatever it answers: interrupted, or told
        # "in progress", nothing else would know to bring the runner back. One
        # that never stopped leaves the list by drop_online_again.
        if rid not in lid_paused:
            new_paused.add(rid)
            save_state(plan.high_ticks, new_paused, online_since)
        if pause_service(rid):
            done_pause.append(rid)
    for rid in plan.to_resume:
        if resume_service(rid):
            done_resume.append(rid)
            new_paused.discard(rid)
            online_since.pop(rid, None)
    save_state(plan.high_ticks, new_paused, online_since)

    if done_pause or done_resume:
        log(
            f"load={load:.2f} high_ticks={plan.high_ticks} "
            f"paused={done_pause or '-'} resumed={done_resume or '-'} "
            f"now_paused={sorted(new_paused) or '-'}"
        )


def _maintenance_running():
    """True while update-host.sh runs. A pass that began before the hold does not
    know of it, and can still start a runner."""
    with (BASE_DIR / ".update.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
    return False


def _not_free():
    """What still keeps a held host in use, for a person to read. Maintenance is
    asked first, so a runner it starts at the end is still seen."""
    maintenance = ["maintenance"] if _maintenance_running() else []
    workers = runner_fleet.worker_cmdlines()
    return maintenance + [
        r.dir.name
        for r in runner_fleet.discover_runners(base_dir=BASE_DIR)
        if service_active(r.dir.name) or not runner_idle(r.dir, workers)
    ]


def hold(minutes):
    """Take no new job for up to `minutes`, and wait until no runner is online.
    A job under way is left to finish. The timer keeps the hold if this stops."""
    if OPT_OUT_FILE.exists():
        print(
            f"{OPT_OUT_FILE} turns this watchdog off, and holds with it",
            file=sys.stderr,
        )
        return 1
    if not service_manager_answers():
        print(
            "cannot reach this user's service manager: sign in as the runners' user"
            " (not through su or sudo) and try again",
            file=sys.stderr,
        )
        return 1
    BASE_DIR.mkdir(parents=True, exist_ok=True)
    until = time.time() + minutes * 60
    HOLD_FILE.write_text(f"{int(until)}\n")
    log(f"held for {minutes} minutes")
    waiting = None
    while hold_until() is not None:
        tick()
        in_use = _not_free()
        if not in_use:
            print(
                f"held: no runner is online, until {datetime.fromtimestamp(until):%H:%M}"
                " (--release ends it sooner)"
            )
            return 0
        if in_use != waiting:
            print(f"waiting for: {' '.join(in_use)}", flush=True)
            waiting = in_use
        time.sleep(HOLD_POLL_SECONDS)
    print("the hold ended before every runner was offline", file=sys.stderr)
    return 1


def release():
    """End a hold now: bring back what is paused, unless the load or the lid
    watchdog says otherwise (then the timer does, as after any pause)."""
    HOLD_FILE.unlink(missing_ok=True)
    log("released")
    tick()
    _, paused = load_state()
    print(f"released; still paused: {' '.join(sorted(paused)) or 'none'}")
    return 0


# ── Timer install / uninstall ─────────────────────────────────────────────────


def install_timer():
    runner_timers.install_timer(
        label=WATCHDOG_LABEL,
        unit=WATCHDOG_UNIT,
        program=SCRIPT_PATH,
        args=["--tick"],
        interval=TICK_SECONDS,
        log=LOG_FILE,
        service_description=(
            "GitHub Actions runner load watchdog (pause runners under high load)"
        ),
        timer_description=f"Run the runner load watchdog every {TICK_SECONDS}s",
        path_env_mac="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
    )


def uninstall_timer():
    runner_timers.uninstall_timer(
        label=WATCHDOG_LABEL,
        unit=WATCHDOG_UNIT,
        message="uninstalled load-watchdog timer",
    )


def status():
    load, high_ticks, paused, _, runners, idle, plan = plan_now()
    until = hold_until()
    print(f"host load (per-core): {load:.2f}   thresholds: pause>{HIGH} resume<{LOW}")
    print(f"runners: {sorted(runners)}")
    print(f"idle:    {sorted(idle)}")
    print(f"state:   high_ticks={high_ticks} paused={sorted(paused)}")
    print(f"opt-out: {OPT_OUT_FILE.exists()}")
    print(
        f"held:    {f'until {datetime.fromtimestamp(until):%H:%M}' if until else 'no'}"
    )
    print(f"next tick would: pause={plan.to_pause} resume={plan.to_resume}")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--tick", action="store_true", help="evaluate once (default)")
    g.add_argument(
        "--status",
        action="store_true",
        help="print load/state and what a tick would do",
    )
    g.add_argument(
        "--hold",
        type=int,
        metavar="MINUTES",
        help="take no new job for up to MINUTES; return once every runner is offline",
    )
    g.add_argument("--release", action="store_true", help="end a hold now")
    g.add_argument(
        "--install-timer",
        action="store_true",
        help="install + start the per-host timer",
    )
    g.add_argument(
        "--uninstall-timer", action="store_true", help="remove the per-host timer"
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="with --tick: evaluate but change nothing",
    )
    args = ap.parse_args()
    if args.dry_run and (args.hold is not None or args.release):
        ap.error("--dry-run goes with --tick")

    if args.hold is not None:
        if not 0 < args.hold <= HOLD_MAX_MINUTES:
            ap.error(f"--hold takes 1 to {HOLD_MAX_MINUTES} minutes")
        return hold(args.hold)
    if args.release:
        return release()
    if args.install_timer:
        install_timer()
    elif args.uninstall_timer:
        uninstall_timer()
    elif args.status:
        status()
    else:  # --tick is the default
        tick(dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
