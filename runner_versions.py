#!/usr/bin/env python3
"""Remove runner versions that no runner on this host still uses.

Runs from update-host.sh on every maintenance tick (each job's end and the 2h
timer). A runner version bump (Renovate, #59) leaves behind, under
~/actions-runner, one set per release, and nothing but a full teardown removed
them:

  .cache/actions-runner-<arch>-<version>.tar.gz   each install's download
  .cache/.deps-installed-<version>                 Linux: dependency marker
  .shared-externals-<version>                      macOS: ~350 MB, shared by
                                                   every runner of that version
  <runner>/bin.<version>, <runner>/externals.<version>
                                                   left by the runner's own
                                                   self-update

The runner's self-update unpacks the new release into bin.<new> and
externals.<new>, points the bin and externals symlinks at them, and keeps the
previous version's folders (it deletes older ones at its next update). On
Linux each runner keeps its own externals, so that is ~350 MB a runner.

What stays:
  - the pinned version (_runner_version.sh): the installers' next install;
  - every version a runner runs (the version its bin symlink names);
  - in a runner's own directory, every version newer than its live one: a
    self-update unpacks it there before switching to it (an older copy of the
    pinned version there goes: installs read only the cache and the shared
    externals);
  - a .shared-externals-<version> any directory's externals symlink still
    points at, runner or not;
  - anything a running process has open (Linux: /proc; macOS: lsof), such as
    an old listener still exiting just after its runner updated itself;
  - everything in a busy runner's directory (runner_fleet.is_busy), and in a
    runner directory whose bin is not a bin.<version> symlink (never updated,
    or an update between moving bin and linking it), where the live version is
    unknown.

The checks run only when there is something to remove, so a tick with nothing
to do costs a directory listing. A failed busy or open-file check removes
nothing and logs one line saying so. Symlinks are never followed. One line per removal; silent otherwise.

Usage:
    ./runner_versions.py             # remove; prints only what it removed
    ./runner_versions.py --dry-run   # print what it would remove, remove nothing
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import runner_fleet

PIN_FILE = Path(__file__).resolve().parent / "_runner_version.sh"
PROBE_TIMEOUT = 60  # s; must not hold update-host.sh's lock for long

_V = r"(\d+\.\d+\.\d+)"
_PIN_RE = re.compile(r'^RUNNER_VERSION="' + _V + r'"\s*$', re.MULTILINE)
_TARBALL_RE = re.compile(r"^actions-runner-.+-" + _V + r"\.tar\.gz$")
_MARKER_RE = re.compile(r"^\.deps-installed-" + _V + r"$")
_SHARED_RE = re.compile(r"^\.shared-externals-" + _V + r"$")
_RUNNER_RE = re.compile(r"^(?:bin|externals)\." + _V + r"$")
_BIN_RE = re.compile(r"^bin\." + _V + r"$")


def _vt(version):
    return tuple(int(p) for p in version.split("."))


def pinned_version(path=PIN_FILE):
    """The RUNNER_VERSION _runner_version.sh sets, or None if unreadable."""
    try:
        m = _PIN_RE.search(Path(path).read_text())
    except OSError:
        return None
    return m.group(1) if m else None


# ── Pure over a directory tree (unit-tested in tests/test_runner_versions.py) ─


def _real(path):
    return os.path.realpath(path)


def live_version(runner_dir):
    """The version a runner runs: its bin symlink's bin.<version>, else None."""
    link = Path(runner_dir) / "bin"
    if not link.is_symlink():
        return None
    m = _BIN_RE.match(Path(os.readlink(link)).name)
    if not m or _real(link) != _real(Path(runner_dir) / m.group(0)):
        return None
    return m.group(1)


def _is_plain(path, *, directory):
    if path.is_symlink():
        return False
    return path.is_dir() if directory else path.is_file()


def candidates(base_dir, pinned):
    """[(path, runner_dir or None)]: what may go, before the busy and open checks."""
    base = Path(base_dir)
    if not pinned or not base.is_dir():
        return []
    # Symlinked directories count for what is in use, but nothing inside one
    # is ever removed.
    subdirs = [d for d in sorted(base.iterdir()) if d.is_dir()]
    runners = [d for d in subdirs if (d / ".runner").is_file()]
    lives = {d: live_version(d) for d in runners}
    keep = {pinned} | {v for v in lives.values() if v}
    linked = {_real(d / "externals") for d in subdirs if (d / "externals").is_symlink()}

    out = []
    cache = base / ".cache"
    if cache.is_dir():
        for f in sorted(cache.iterdir()):
            m = _TARBALL_RE.match(f.name) or _MARKER_RE.match(f.name)
            if m and m.group(1) not in keep and _is_plain(f, directory=False):
                out.append((f, None))
    for d in sorted(base.iterdir()):
        m = _SHARED_RE.match(d.name)
        if not m or m.group(1) in keep or not _is_plain(d, directory=True):
            continue
        if not any(_inside(p, _real(d)) for p in linked):
            out.append((d, None))
    for rd in runners:
        live = lives[rd]
        if live is None or rd.is_symlink():
            continue
        for d in sorted(rd.iterdir()):
            m = _RUNNER_RE.match(d.name)
            if not m or _vt(m.group(1)) >= _vt(live):
                continue
            if _is_plain(d, directory=True) and _real(d) not in linked:
                out.append((d, rd))
    return out


def _inside(path, root):
    return path == root or path.startswith(root + os.sep)


def _size(path):
    if path.is_file():
        return path.stat().st_size
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(dirpath, f)).st_size
            except OSError:
                pass
    return total


def _human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def _remove(path):
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def run(base_dir, *, pinned, busy_dirs, open_paths, dry_run=False):
    """Remove what no runner uses; return one line per removal (or failure)."""
    found = candidates(base_dir, pinned)
    if not found:
        return []
    try:
        busy = {_real(d) for d in busy_dirs()}
        opened = [os.path.normpath(p) for p in open_paths()]
    except Exception as e:
        # Unknown is in use: remove nothing this tick, and say why, so a
        # check that keeps failing does not stop the cleanup unnoticed.
        return [f"runner versions: skipped, check failed: {e}"]

    base = Path(base_dir)
    lines = []
    for path, runner_dir in found:
        if runner_dir is not None and _real(runner_dir) in busy:
            continue
        root = _real(path)
        if any(_inside(p, root) for p in opened):
            continue
        rel = path.relative_to(base)
        if dry_run:
            lines.append(f"runner versions: would remove {rel} ({_human(_size(path))})")
            continue
        try:
            size = _size(path)
            _remove(path)
        except OSError as e:
            lines.append(f"runner versions: failed to remove {rel}: {e}")
            continue
        lines.append(f"runner versions: removed {rel} ({_human(size)})")
    return lines


# ── Adapters (real OS state) ─────────────────────────────────────────────────


def busy_dirs(base_dir=None):
    """Directories of this host's busy runners; raises if `ps` fails.

    runner_fleet.worker_cmdlines() reads a failed or empty `ps` as "no
    workers", which here would read as idle. A working `ps -A` always lists at
    least itself, so no output is a failure too.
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
    workers = [ln for ln in r.stdout.splitlines() if "Runner.Worker" in ln]
    return {
        rn.dir
        for rn in runner_fleet.discover_runners(base_dir)
        if runner_fleet.is_busy(rn, workers)
    }


def _paths_from_maps(text):
    out = []
    for ln in text.splitlines():
        parts = ln.split(None, 5)
        if len(parts) == 6 and parts[5].startswith("/"):
            p = parts[5].strip()
            out.append(p[: -len(" (deleted)")] if p.endswith(" (deleted)") else p)
    return out


def _paths_from_lsof(text):
    return [ln[1:] for ln in text.splitlines() if ln.startswith("n/")]


def open_paths():
    """Paths this user's processes run from, have mapped, or sit in.

    Linux: each process's exe, cwd and mapped files from /proc (processes of
    other users are unreadable and skipped; runners run as this user). macOS:
    lsof's txt (executables and mapped files) and cwd entries. Raises if
    nothing could be read.
    """
    if os.path.isdir("/proc/self"):
        out = []
        others = 0
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            read_any = False
            proc = f"/proc/{pid}"
            for link in ("exe", "cwd"):
                try:
                    out.append(os.readlink(f"{proc}/{link}").removesuffix(" (deleted)"))
                    read_any = True
                except OSError:
                    pass
            try:
                with open(f"{proc}/maps") as f:
                    out.extend(_paths_from_maps(f.read()))
            except OSError:
                pass
            if read_any and int(pid) != os.getpid():
                others += 1
        if not others:
            raise OSError("no other process could be read from /proc")
        return out
    r = subprocess.run(
        ["lsof", "-n", "-w", "-a", "-u", str(os.getuid()), "-d", "txt,cwd", "-F", "n"],
        capture_output=True,
        text=True,
        timeout=PROBE_TIMEOUT,
        check=False,
    )
    out = _paths_from_lsof(r.stdout)
    if not out:
        raise OSError(f"lsof found nothing (rc={r.returncode})")
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--dry-run", action="store_true", help="print what would go, remove nothing"
    )
    args = ap.parse_args(argv)
    lines = run(
        runner_fleet.RUNNER_BASE,
        pinned=pinned_version(),
        busy_dirs=busy_dirs,
        open_paths=open_paths,
        dry_run=args.dry_run,
    )
    for ln in lines:
        print(ln)
    return 0


if __name__ == "__main__":
    sys.exit(main())
