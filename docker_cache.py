#!/usr/bin/env python3
"""Keep this host's Docker build cache under a bound, preferably while no runner is busy.

Runs from update-host.sh on every maintenance tick (each job's end and the 2h
timer). Nothing else in the fleet touches the build cache, and repos whose jobs
build images add to it on every run: three Linux hosts measured 203, 157 and
65 GB and still growing. The daemon's own garbage collection did not keep
them down.

Docker's own prune does the work. Least recently used records go first, so
the layers recent jobs used stay warm, and the prune stops once the cache is
under the bound; a tick where it already is reclaims nothing:

  Engine 28+ (API 1.48) with a buildx that has --max-used-space:
      docker buildx prune --builder <context> --force --all --max-used-space 40gb
  Anything older:
      docker builder prune --force --all --keep-storage 40gb

--max-used-space is gated on the engine as well as the CLI. Before API 1.48
the daemon's BuildKit has no such field: it would ignore the bound and remove
all unused cache. --keep-storage is the bound those engines understand.
--builder names the current context's builder, the daemon's own cache that
`docker system df` reports (on OrbStack it is called "orbstack", not
"default"), rather than whichever builder a `buildx use` last selected.

Busy is the fleet's one busy signal (runner_fleet.is_busy, a live
Runner.Worker under a runner's directory), over every runner on the host,
label-only pool runners included. It is checked before docker is touched at
all, and a failed check reads as busy. It is checked once per tick: a job
that starts during a long prune shares the disk with it, but BuildKit never
removes a record a running build uses, so that is accepted.

A busy skip is quiet, but a host with many runners can be busy at every tick
for days while its cache grows. docker-cache.state remembers when the run of
busy ticks began. After a day of them, once a day, the tick measures the cache
read-only (`docker system df`); over the bound, it prunes anyway, for the
reason above, and logs one line saying so. Under it, nothing is logged.

The log line after a prune gives sizes in GiB, the bound's unit (docker
prints decimal GB: 44.38GB is 41.3 GiB), and the size `docker system df`
measures afterwards. That can stay a little over the bound after a full
prune: BuildKit's total, which it brings under the bound, leaves out records
an image shares, while docker system df counts them too.

A prune is cut off after 30 minutes, so a tick holds update-host.sh's lock for
about that long at most (a few minutes more for the probes and measurements
around it). The first prune of a 200 GB cache can take that long, because a
bounded prune removes one record per pass over all of them. It loses nothing:
each removal is committed, so the next tick carries on from where it stopped.
Several smaller bounds in one tick would make the same passes; a longer
limit would only hold the lock longer.

The bound is CI_DOCKER_CACHE_MAX_GIB (default 40), read like update-host.sh's
CI_DISK_* thresholds; 0 turns the prune off.

Usage:
    ./docker_cache.py             # prune if idle; prints only what it reclaimed
    ./docker_cache.py --dry-run   # print the plan and why, run nothing
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections import namedtuple
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import runner_fleet

# 40 GiB: twice Docker Desktop's default (20 GB, sized for one developer's
# builds), because a runner host builds several repos' images, and a fifth of
# the largest cache measured. Least recently used records go first, so what
# recent jobs built from stays warm.
DEFAULT_MAX_GIB = 40
ENV_KEY = "CI_DOCKER_CACHE_MAX_GIB"
MAX_USED_SPACE_MIN_API = (1, 48)  # Docker Engine 28.0

GIB = 2**30  # docker reads the bound's "40gb" as GiB

PROBE_TIMEOUT = 30  # s; a wedged daemon must not hold update-host.sh's lock
MEASURE_TIMEOUT = 120  # s; system df sizes every record, slower on a big cache
PRUNE_TIMEOUT = 1800  # s; the first prune of a 200 GB cache takes a while

# Busy at every tick for this long: measure, and prune anyway if over the
# bound, at most once per this long. A day is twelve 2h timer ticks.
BUSY_PRUNE_AFTER = 24 * 3600  # s
# A gap this long since the last tick (host asleep, off, or ticks lost to the
# lock) starts a new streak: nothing saw the runners busy in between. Over
# one 2h timer interval, with room for a late timer.
STREAK_GAP = 3 * 3600  # s
STATE_FILE = Path.home() / "actions-runner" / "docker-cache.state"

# What the probes found about this host's Docker; None when there is no
# reachable daemon.
Engine = namedtuple("Engine", ["api_version", "buildx_max_used_space", "builder"])


# ── Pure (unit-tested in tests/test_docker_cache.py) ──────────────────────────


def max_gib(env):
    """The bound in GiB: CI_DOCKER_CACHE_MAX_GIB, else the default.

    A malformed value keeps the default rather than turning the prune off or
    into "keep nothing".
    """
    raw = env.get(ENV_KEY, "")
    if re.fullmatch(r"\d+", raw.strip()):
        return int(raw)
    return DEFAULT_MAX_GIB


def _api_tuple(version):
    try:
        return tuple(int(p) for p in version.split("."))
    except (AttributeError, ValueError):
        return ()


def plan(*, max_gib, engine):
    """(argv, reason): the prune to run, or (None, why nothing runs)."""
    if max_gib <= 0:
        return None, f"off ({ENV_KEY}=0)"
    if engine is None:
        return None, "no reachable docker daemon"
    bound = f"{max_gib}gb"  # docker reads this as GiB
    if engine.buildx_max_used_space and (
        _api_tuple(engine.api_version) >= MAX_USED_SPACE_MIN_API
    ):
        cmd = ["docker", "buildx", "prune", "--builder", engine.builder]
        cmd += ["--force", "--all", "--max-used-space", bound]
        return cmd, f"API {engine.api_version}: bound with --max-used-space"
    cmd = ["docker", "builder", "prune", "--force", "--all", "--keep-storage", bound]
    return cmd, f"API {engine.api_version}: bound with --keep-storage"


_TOTAL_RE = re.compile(r"^Total(?: reclaimed space)?:\s*(\S+)", re.MULTILINE)


def _reclaimed(output):
    """The size the prune reports reclaiming, or None if it reclaimed nothing."""
    found = _TOTAL_RE.findall(output or "")
    if not found or re.fullmatch(r"0(\.0+)?\s*B?", found[-1]):
        return None
    return found[-1]


_SIZE_RE = re.compile(r"\s*(\d+(?:\.\d+)?)\s*(?:([kKMGTP])(i?))?B\s*")


def _bytes(text):
    """Bytes in a size docker prints, or None.

    docker prints decimal units ("44.38GB" is 44.38e9 bytes, 41.3 GiB); the
    binary spellings (GiB) are read as binary.
    """
    m = _SIZE_RE.fullmatch(text or "")
    if not m:
        return None
    number, prefix, binary = m.groups()
    if not prefix:
        return float(number)
    power = "KMGTP".index(prefix.upper()) + 1
    return float(number) * (1024 if binary else 1000) ** power


def _gib(n):
    return f"{n / GIB:.1f} GiB"


def _when(value):
    """A stored epoch, or None if missing or malformed."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def run(
    *,
    max_gib,
    any_busy,
    probe,
    execute,
    measure=lambda: None,
    state=None,
    now=None,
    verbose=False,
):
    """Prune if no runner is busy, or after a day of busy ticks over the bound.

    Returns (line to log, "" for nothing; the state to save for next tick).
    The state is {"busy_since", "checked_at", "last_tick"} epochs while every
    tick finds a runner busy, and {} once one does not.
    """
    now = time.time() if now is None else now
    state = state if isinstance(state, dict) else {}
    keep = {}  # what the next tick reads; {} ends a busy streak

    def skip(why):
        return (f"docker build cache: skipped, {why}" if verbose else ""), keep

    if max_gib <= 0:
        return skip(f"off ({ENV_KEY}=0)")

    lead = ""  # set when a busy host is pruned anyway
    if any_busy():
        since = _when(state.get("busy_since"))
        checked = _when(state.get("checked_at"))
        last = _when(state.get("last_tick"))
        if since is None or last is None or now - last > STREAK_GAP:
            since, checked = now, None  # a new streak
        keep = {"busy_since": since, "checked_at": checked, "last_tick": now}
        busy = "a runner on this host is busy"
        if now - since < BUSY_PRUNE_AFTER:
            return skip(busy)
        if checked is not None and now - checked < BUSY_PRUNE_AFTER:
            return skip(busy)
        # A day of busy ticks: look, read-only, once a day. BuildKit never
        # removes a record a running build uses, so pruning now is safe; it
        # costs the running job some disk bandwidth, which a cache growing
        # without bound would cost far more.
        keep["checked_at"] = now
        engine = probe()
        before = measure() if engine is not None else None
        if before is None or before <= max_gib * GIB:
            return skip(busy)
        hours = (now - since) / 3600
        lead = (
            f"{_gib(before)} and a runner busy at every tick for {hours:.0f}h, "
            "pruned anyway: "
        )
    else:
        engine = probe()

    cmd, why = plan(max_gib=max_gib, engine=engine)
    if cmd is None:
        return skip(why)
    rc, output = execute(cmd)
    bound = f"bound {max_gib} GiB"
    shared_note = f"{bound}, which leaves out cache records an image also uses"

    def now_size(explain=False):
        after = measure()
        if after is None:
            return f" ({bound})"
        if explain and after > max_gib * GIB:
            # BuildKit's total leaves out records an image shares;
            # docker system df counts them too.
            return f", now {_gib(after)} by docker system df ({shared_note})"
        return f", now {_gib(after)} ({bound})"

    if rc == 124:
        # BuildKit commits each removal, so what this run removed stays
        # removed and the next tick carries on from there.
        return (
            f"docker build cache: {lead}prune stopped at its "
            f"{PRUNE_TIMEOUT // 60}-minute limit{now_size()}; the next tick "
            "continues"
        ), keep
    if rc != 0:
        tail = (output or "").strip().splitlines()[-1:] or ["no output"]
        return (
            f"docker build cache: {lead}prune failed (rc={rc}): {tail[0]}{now_size()}"
        ), keep
    size = _reclaimed(output)
    if size is None:
        if lead:
            return f"docker build cache: {lead}reclaimed nothing ({shared_note})", keep
        return skip(f"already under {max_gib} GiB")
    n = _bytes(size)
    reclaimed = _gib(n) if n is not None else size
    return (
        f"docker build cache: {lead}reclaimed {reclaimed}{now_size(explain=True)}"
    ), keep


# ── Adapters (real OS state) ─────────────────────────────────────────────────


def _worker_cmdlines():
    """Runner.Worker command lines from one `ps` scan; raises if `ps` fails.

    runner_fleet.worker_cmdlines() reads a failed or empty `ps` as "no
    workers", which here would read as idle and let the prune run. A working
    `ps -A` always lists at least itself, so no output is a failure too.
    """
    r = subprocess.run(
        ["ps", "-A", "-o", "command="],
        capture_output=True,
        text=True,
        timeout=PROBE_TIMEOUT,
        check=False,
    )
    if r.returncode != 0 or not r.stdout.strip():
        raise OSError(f"ps failed (rc={r.returncode})")
    return [ln for ln in r.stdout.splitlines() if "Runner.Worker" in ln]


def any_runner_busy(*, discover=runner_fleet.discover_runners, workers=None):
    """True if any runner on this host is running a job. Fails toward busy."""
    workers = workers or _worker_cmdlines
    try:
        ps = workers()
        return any(runner_fleet.is_busy(r, ps) for r in discover())
    except Exception:
        return True


def _docker(args, timeout=PROBE_TIMEOUT):
    try:
        r = subprocess.run(
            ["docker", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""
    return r.returncode, r.stdout + r.stderr


def probe():
    """This host's Engine, or None when docker is absent or its daemon is down."""
    if not shutil.which("docker"):
        return None
    rc, out = _docker(["version", "--format", "{{.Server.APIVersion}}"])
    api = out.strip()
    if rc != 0 or not _api_tuple(api):
        return None
    rc, out = _docker(["context", "show"])
    builder = out.strip() if rc == 0 and out.strip() else "default"
    rc, out = _docker(["buildx", "prune", "--help"])
    return Engine(api, rc == 0 and "--max-used-space" in out, builder)


def measure():
    """The build cache's size in bytes as `docker system df` reports it, or None.

    Read-only. Every record counts, those an image shares included.
    """
    rc, out = _docker(["system", "df", "--format", "{{json .}}"], MEASURE_TIMEOUT)
    if rc != 0:
        return None
    for line in out.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("Type") == "Build Cache":
            return _bytes(row.get("Size"))
    return None


def load_state():
    """The busy streak saved by the last tick; {} if missing or unreadable."""
    try:
        data = json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(state):
    """Best-effort: a failed write only restarts the busy streak's clock."""
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(state))
    except OSError:
        pass


def execute(cmd):
    try:
        r = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=PRUNE_TIMEOUT,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {PRUNE_TIMEOUT}s"
    except OSError as e:
        return 127, str(e)
    return r.returncode, r.stdout + r.stderr


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--dry-run", action="store_true", help="print the plan, run nothing"
    )
    args = ap.parse_args(argv)
    bound = max_gib(os.environ)

    if args.dry_run:
        busy = any_runner_busy()
        engine = probe()
        cmd, why = plan(max_gib=bound, engine=engine)
        size = measure() if engine is not None else None
        since = _when(load_state().get("busy_since"))
        print(f"bound: {bound} GiB ({ENV_KEY})")
        print(
            f"cache: {_gib(size) if size is not None else 'unknown'} (docker system df)"
        )
        print(f"busy: {'yes, would skip' if busy else 'no'}")
        if since is not None:
            hours = (time.time() - since) / 3600
            print(f"busy at every tick for: {hours:.0f}h (prunes anyway after 24h)")
        print(f"plan: {' '.join(cmd) if cmd else 'nothing'} ({why})")
        return 0

    msg, state = run(
        max_gib=bound,
        any_busy=any_runner_busy,
        probe=probe,
        execute=execute,
        measure=measure,
        state=load_state(),
    )
    save_state(state)
    if msg:
        print(msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
