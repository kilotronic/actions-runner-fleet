"""Tests for _fs_health.sh, the filesystem-pressure lines in status.sh.

A host that has run out of room fails jobs without ever mentioning space: a
package manager cannot write its signature splits and dies behind a wall of GPG
errors, a browser install reports success with nothing runnable in it. Both
shapes cost real runs here before anything reported the cause, which is why the
report exists at all — and why it covers the temp filesystem, not just the
volume. A tmpfs /tmp is the one that bites hardest: it is capped far below the
disk and it spends RAM.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
LIB = REPO / "_fs_health.sh"
BASH = shutil.which("bash")


def _stub(path, body):
    path.write_text(f"#!/usr/bin/env bash\n{body}\n")
    path.chmod(0o755)


def _run(tmp_path, args, *, avail_kb, used_pct, fstype="ext4"):
    """Call fs_report with df and stat stubbed to a chosen filesystem state."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    _stub(
        bin_dir / "df",
        f'echo "Filesystem 1024-blocks Used Available Capacity Mounted"\n'
        f'echo "stub 100 100 {avail_kb} {used_pct}% /x"',
    )
    _stub(bin_dir / "stat", f'echo "{fstype}"')
    script = f'PATH="{bin_dir}:$PATH"; . "{LIB}"; fs_report {args}'
    return subprocess.run(
        [BASH, "-c", script], capture_output=True, text=True, check=False
    ).stdout.rstrip("\n")


@pytest.mark.skipif(not BASH, reason="bash not available")
class TestFsReport:
    def test_reports_free_space_and_used_percent(self, tmp_path):
        out = _run(tmp_path, "disk /x 40 85", avail_kb=200 * 1048576, used_pct=20)
        assert "200GiB free" in out
        assert "20% used" in out

    def test_uses_the_label_it_is_given(self, tmp_path):
        out = _run(tmp_path, "tmp /x 1 85", avail_kb=5 * 1048576, used_pct=20)
        assert out.startswith("  tmp:")

    def test_flags_low_when_both_thresholds_are_crossed(self, tmp_path):
        out = _run(tmp_path, "tmp /x 1 85", avail_kb=100 * 1024, used_pct=99)
        assert "LOW" in out

    def test_healthy_when_only_one_threshold_is_crossed(self, tmp_path):
        # A big volume can sit above the used-% line with plenty left.
        out = _run(tmp_path, "disk /x 40 85", avail_kb=200 * 1048576, used_pct=90)
        assert "LOW" not in out

    def test_a_tmpfs_is_named_as_ram_backed(self, tmp_path):
        out = _run(
            tmp_path, "tmp /x 1 85", avail_kb=5 * 1048576, used_pct=20, fstype="tmpfs"
        )
        assert "RAM-backed" in out

    def test_a_disk_filesystem_is_not_called_ram_backed(self, tmp_path):
        out = _run(tmp_path, "disk /x 40 85", avail_kb=200 * 1048576, used_pct=20)
        assert "RAM-backed" not in out

    def test_a_low_note_is_appended_when_given(self, tmp_path):
        out = _run(
            tmp_path, "disk /x 40 85 'convergence will prune'", avail_kb=0, used_pct=99
        )
        assert "convergence will prune" in out


@pytest.mark.skipif(not BASH, reason="bash not available")
class TestWriteReport:
    """A disk that holds one small write for seconds slows every job on it, while
    copying a large file looks as fast as ever."""

    def report(self, path, slow_ms):
        return subprocess.run(
            [BASH, "-c", f'set -euo pipefail; . "{LIB}"; write_report writes "{path}"'],
            capture_output=True,
            text=True,
            check=True,
            env={**os.environ, "CI_SLOW_WRITE_MS": str(slow_ms)},
        ).stdout

    def test_reports_the_median_and_the_worst_and_leaves_no_file(self, tmp_path):
        out = self.report(tmp_path, 60_000)
        assert re.fullmatch(
            rf"  writes: small writes take [\d.]+ ms, worst \d+ ms on {tmp_path}\n", out
        )
        assert list(tmp_path.iterdir()) == []

    def test_flags_a_worst_write_over_the_limit(self, tmp_path):
        assert "SLOW" in self.report(tmp_path, 0)

    def test_an_unwritable_dir_says_nothing(self, tmp_path):
        assert self.report(tmp_path / "missing", 1000) == ""


class TestInstallersBakeTmpdir:
    """A freshly installed runner must get TMPDIR too, not only converged ones.

    apply.py converges TMPDIR into existing runners, but that loop reads the
    dirs that existed BEFORE the install, so a runner installed this pass would
    otherwise run its first jobs against the shared /tmp and only pick up its
    own dir on the next convergence tick — exactly the window the fix exists to
    close. The installers therefore write the line themselves, derived from the
    runner dir so it cannot drift from what apply.py computes.
    """

    INSTALLERS = ["install-linux.sh", "install.sh"]

    @pytest.mark.parametrize("installer", INSTALLERS)
    def test_installer_writes_a_tmpdir_line(self, installer):
        text = (REPO / installer).read_text()
        assert "TMPDIR=" in text, f"{installer} never writes TMPDIR into .env"

    @pytest.mark.parametrize("installer", INSTALLERS)
    def test_installer_derives_tmpdir_from_the_runner_dir(self, installer):
        # Must be the runner's own _tmp, matching apply.py's runner_env_updates.
        text = (REPO / installer).read_text()
        assert "TMPDIR=$RUNNER_DIR/_tmp" in text or "TMPDIR=${RUNNER_DIR}/_tmp" in text

    def test_apply_and_installer_agree_on_the_path_shape(self):
        """apply.py's computed path must end in the same <dir>/_tmp the installers write."""
        import importlib.util

        spec = importlib.util.spec_from_file_location("apply_mod", REPO / "apply.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        got = mod.runner_env_updates("app-1", ci_slots=1, e2e_workers=None, gated=False)
        assert got["TMPDIR"].endswith("/app-1/_tmp")
