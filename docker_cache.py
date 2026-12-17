#!/usr/bin/env python3
"""Keep this host's Docker build cache under a bound, never while a runner is busy.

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

The bound is CI_DOCKER_CACHE_MAX_GIB (default 40), read like update-host.sh's
CI_DISK_* thresholds; 0 turns the prune off.

Usage:
    ./docker_cache.py             # prune if idle; prints only what it reclaimed
    ./docker_cache.py --dry-run   # print the plan and why, run nothing
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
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

PROBE_TIMEOUT = 30  # s; a wedged daemon must not hold update-host.sh's lock
PRUNE_TIMEOUT = 1800  # s; the first prune of a 200 GB cache takes a while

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


def run(*, max_gib, any_busy, probe, execute, verbose=False):
    """Prune if no runner is busy; return the line to log ("" for nothing)."""

    def skip(why):
        return f"docker build cache: skipped, {why}" if verbose else ""

    if any_busy():
        return skip("a runner on this host is busy")
    cmd, why = plan(max_gib=max_gib, engine=probe() if max_gib > 0 else None)
    if cmd is None:
        return skip(why)
    rc, output = execute(cmd)
    if rc != 0:
        tail = (output or "").strip().splitlines()[-1:] or ["no output"]
        return f"docker build cache: prune failed (rc={rc}): {tail[0]}"
    size = _reclaimed(output)
    if size is None:
        return skip(f"already under {max_gib} GiB")
    return f"docker build cache: pruned to at most {max_gib} GiB, reclaimed {size}"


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
        cmd, why = plan(max_gib=bound, engine=probe())
        print(f"bound: {bound} GiB ({ENV_KEY})")
        print(f"busy: {'yes, would skip' if busy else 'no'}")
        print(f"plan: {' '.join(cmd) if cmd else 'nothing'} ({why})")
        return 0

    msg = run(max_gib=bound, any_busy=any_runner_busy, probe=probe, execute=execute)
    if msg:
        print(msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
