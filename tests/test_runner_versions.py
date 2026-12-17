"""Tests for runner_versions.py: maintenance removes runner versions that no
runner on the host still uses.

Each install after a runner version bump caches another tarball (and, on
Linux, a per-version dependency marker), and on macOS another
.shared-externals-<version> folder of about 350 MB. Each runner that updates
itself keeps its previous bin.<version> and externals.<version> folders beside
the live ones. Nothing removed any of them short of a full teardown.

Every test builds a fake ~/actions-runner under pytest's tmp_path and injects
the busy and open-file probes, so no test reads or removes a real runner's
files or scans real processes.
"""

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
spec = importlib.util.spec_from_file_location(
    "runner_versions", REPO / "runner_versions.py"
)
runner_versions = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner_versions)

PINNED = "2.339.1"
OLD = "2.336.0"
LIVE = "2.338.2"


def _dir(path):
    path.mkdir(parents=True, exist_ok=True)
    (path / "file").write_text("x" * 10)
    return path


def _runner(base, name, live=None, shared=None):
    """A runner dir; `live` makes bin/externals symlinks to bin.<v>/externals.<v>
    as the runner's self-update leaves them; `shared` points externals at the
    host's .shared-externals-<v> as install.sh does on macOS."""
    rd = base / name
    rd.mkdir(parents=True)
    (rd / ".runner").write_text('{"agentName": "h-%s"}' % name)
    if live:
        _dir(rd / f"bin.{live}")
        _dir(rd / f"externals.{live}")
        (rd / "bin").symlink_to(rd / f"bin.{live}")
        (rd / "externals").symlink_to(rd / f"externals.{live}")
    else:
        _dir(rd / "bin")
        if shared:
            (rd / "externals").symlink_to(base / f".shared-externals-{shared}")
        else:
            _dir(rd / "externals")
    return rd


@pytest.fixture
def base(tmp_path):
    b = tmp_path / "actions-runner"
    cache = b / ".cache"
    cache.mkdir(parents=True)
    for v in (OLD, LIVE, PINNED):
        (cache / f"actions-runner-linux-x64-{v}.tar.gz").write_text("t")
        (cache / f".deps-installed-{v}").write_text("")
    return b


def _run(base, *, busy=(), open_paths=(), pinned=PINNED, calls=None):
    calls = calls if calls is not None else {}

    def busy_dirs():
        calls["busy"] = calls.get("busy", 0) + 1
        return {Path(p) for p in busy}

    def opened():
        calls["open"] = calls.get("open", 0) + 1
        return list(open_paths)

    return runner_versions.run(
        base, pinned=pinned, busy_dirs=busy_dirs, open_paths=opened
    )


class TestCache:
    def test_old_tarballs_and_markers_go_and_the_pinned_ones_stay(self, base):
        lines = _run(base)
        left = sorted(p.name for p in (base / ".cache").iterdir())
        assert left == [
            f".deps-installed-{PINNED}",
            f"actions-runner-linux-x64-{PINNED}.tar.gz",
        ]
        assert any(f"actions-runner-linux-x64-{OLD}.tar.gz" in ln for ln in lines)

    def test_a_version_a_runner_runs_is_kept(self, base):
        _runner(base, "app-1", live=LIVE)
        _run(base)
        assert (base / ".cache" / f"actions-runner-linux-x64-{LIVE}.tar.gz").exists()
        assert not (base / ".cache" / f"actions-runner-linux-x64-{OLD}.tar.gz").exists()

    def test_other_files_in_the_cache_are_left_alone(self, base):
        (base / ".cache" / "notes.txt").write_text("keep")
        _run(base)
        assert (base / ".cache" / "notes.txt").exists()


class TestSharedExternals:
    def test_an_unused_old_version_goes(self, base):
        _dir(base / f".shared-externals-{OLD}")
        _dir(base / f".shared-externals-{PINNED}")
        lines = _run(base)
        assert not (base / f".shared-externals-{OLD}").exists()
        assert (base / f".shared-externals-{PINNED}").exists()
        assert any(f".shared-externals-{OLD}" in ln for ln in lines)

    def test_one_a_runner_still_points_at_stays(self, base):
        _dir(base / f".shared-externals-{OLD}")
        _runner(base, "app-1", shared=OLD)
        _run(base)
        assert (base / f".shared-externals-{OLD}").exists()

    def test_one_a_dir_without_a_runner_file_points_at_stays(self, base):
        # A runner mid-install, or one whose .runner is damaged, still uses it.
        _dir(base / f".shared-externals-{OLD}")
        rd = _runner(base, "app-1", shared=OLD)
        (rd / ".runner").unlink()
        _run(base)
        assert (base / f".shared-externals-{OLD}").exists()

    def test_one_a_process_still_runs_from_stays(self, base):
        # macOS: a runner that updated itself keeps its service's node running
        # from the externals it was started with until it restarts.
        old = _dir(base / f".shared-externals-{OLD}")
        _runner(base, "app-1", live=LIVE)
        _run(base, open_paths=[str(old.resolve() / "node20" / "bin" / "node")])
        assert old.exists()

    def test_the_live_version_of_any_runner_stays(self, base):
        _dir(base / f".shared-externals-{LIVE}")
        _runner(base, "app-1", live=LIVE)
        _run(base)
        assert (base / f".shared-externals-{LIVE}").exists()

    def test_a_symlinked_candidate_is_never_followed(self, base, tmp_path):
        outside = _dir(tmp_path / "elsewhere")
        (base / f".shared-externals-{OLD}").symlink_to(outside)
        _run(base)
        assert (outside / "file").exists()


class TestRunnerDirs:
    def test_versions_older_than_the_live_one_go(self, base):
        rd = _runner(base, "app-1", live=LIVE)
        _dir(rd / f"bin.{OLD}")
        _dir(rd / f"externals.{OLD}")
        lines = _run(base)
        assert not (rd / f"bin.{OLD}").exists()
        assert not (rd / f"externals.{OLD}").exists()
        assert (rd / f"bin.{LIVE}" / "file").exists()
        assert (rd / f"externals.{LIVE}" / "file").exists()
        assert (rd / "bin").resolve() == (rd / f"bin.{LIVE}").resolve()
        assert any(f"app-1/bin.{OLD}" in ln for ln in lines)

    def test_a_newer_version_an_update_is_unpacking_stays(self, base):
        rd = _runner(base, "app-1", live=OLD)
        _dir(rd / f"bin.{LIVE}")
        _dir(rd / f"externals.{LIVE}")
        _run(base)
        assert (rd / f"bin.{LIVE}").exists()
        assert (rd / f"externals.{LIVE}").exists()

    def test_an_older_copy_of_the_pinned_version_in_a_runner_dir_goes(self, base):
        # Installs read only the cache and the shared externals, never this.
        rd = _runner(base, "app-1", live="2.340.0")
        _dir(rd / f"bin.{PINNED}")
        _run(base)
        assert not (rd / f"bin.{PINNED}").exists()
        assert (base / ".cache" / f"actions-runner-linux-x64-{PINNED}.tar.gz").exists()

    def test_a_symlinked_runner_dir_keeps_its_shared_externals_and_contents(
        self, base, tmp_path
    ):
        _dir(base / f".shared-externals-{OLD}")
        real = _runner(tmp_path / "elsewhere", "app-9")
        shutil.rmtree(real / "externals")
        (real / "externals").symlink_to(base / f".shared-externals-{OLD}")
        (base / "app-9").symlink_to(real)
        _run(base)
        assert (base / f".shared-externals-{OLD}").exists()

    def test_nothing_inside_a_symlinked_runner_dir_is_removed(self, base, tmp_path):
        real = _runner(tmp_path / "elsewhere", "app-9", live=LIVE)
        _dir(real / f"bin.{OLD}")
        (base / "app-9").symlink_to(real)
        _run(base)
        assert (real / f"bin.{OLD}").exists()

    def test_a_busy_runner_dir_is_not_touched(self, base):
        rd = _runner(base, "app-1", live=LIVE)
        _dir(rd / f"bin.{OLD}")
        _run(base, busy=[rd])
        assert (rd / f"bin.{OLD}").exists()

    def test_an_idle_runner_beside_a_busy_one_is_cleaned(self, base):
        busy = _runner(base, "app-1", live=LIVE)
        idle = _runner(base, "app-2", live=LIVE)
        _dir(busy / f"bin.{OLD}")
        _dir(idle / f"bin.{OLD}")
        _run(base, busy=[busy])
        assert (busy / f"bin.{OLD}").exists()
        assert not (idle / f"bin.{OLD}").exists()

    def test_a_version_a_process_still_runs_from_stays(self, base):
        # The old listener can still be exiting just after an update.
        rd = _runner(base, "app-1", live=LIVE)
        _dir(rd / f"bin.{OLD}")
        _run(base, open_paths=[str((rd / f"bin.{OLD}").resolve() / "Runner.Listener")])
        assert (rd / f"bin.{OLD}").exists()

    def test_a_runner_whose_bin_is_not_a_version_link_is_not_touched(self, base):
        # Never updated, or an update is between moving bin and linking it:
        # which version is live is unknown, so nothing there is removed.
        rd = _runner(base, "app-1")
        _dir(rd / f"bin.{OLD}")
        _run(base)
        assert (rd / f"bin.{OLD}").exists()

    def test_a_prefix_match_is_not_in_use(self, base):
        # bin.2.336.0 must not read as in use because bin.2.336.01 is open.
        rd = _runner(base, "app-1", live=LIVE)
        _dir(rd / f"bin.{OLD}")
        _run(base, open_paths=[str((rd / f"bin.{OLD}1").resolve() / "x")])
        assert not (rd / f"bin.{OLD}").exists()


class TestSafety:
    def test_nothing_to_remove_is_quiet_and_probes_nothing(self, base):
        for v in (OLD, LIVE):
            (base / ".cache" / f"actions-runner-linux-x64-{v}.tar.gz").unlink()
            (base / ".cache" / f".deps-installed-{v}").unlink()
        calls = {}
        assert _run(base, calls=calls) == []
        assert calls == {}

    def test_a_failed_busy_check_removes_nothing(self, base):
        rd = _runner(base, "app-1", live=LIVE)
        _dir(rd / f"bin.{OLD}")

        def boom():
            raise OSError("ps failed")

        lines = runner_versions.run(
            base, pinned=PINNED, busy_dirs=boom, open_paths=lambda: []
        )
        assert lines == ["runner versions: skipped, check failed: ps failed"]
        assert (rd / f"bin.{OLD}").exists()
        assert (base / ".cache" / f"actions-runner-linux-x64-{OLD}.tar.gz").exists()

    def test_a_failed_open_file_check_removes_nothing(self, base):
        _dir(base / f".shared-externals-{OLD}")

        def boom():
            raise OSError("lsof failed")

        lines = runner_versions.run(
            base, pinned=PINNED, busy_dirs=lambda: set(), open_paths=boom
        )
        assert lines == ["runner versions: skipped, check failed: lsof failed"]
        assert (base / f".shared-externals-{OLD}").exists()

    def test_a_dry_run_removes_nothing(self, base):
        rd = _runner(base, "app-1", live=LIVE)
        _dir(rd / f"bin.{OLD}")
        _dir(base / f".shared-externals-{OLD}")
        before = sorted(str(p) for p in base.rglob("*"))
        lines = runner_versions.run(
            base,
            pinned=PINNED,
            busy_dirs=lambda: set(),
            open_paths=lambda: [],
            dry_run=True,
        )
        assert sorted(str(p) for p in base.rglob("*")) == before
        assert lines and all("would remove" in ln for ln in lines)

    def test_a_folder_already_gone_is_a_failure_line_not_a_crash(self, base):
        # The runner's own update cleanup may delete it first.
        rd = _runner(base, "app-1", live=LIVE)
        _dir(rd / f"bin.{OLD}")
        real = runner_versions._remove

        def racing(path):
            if path.name == f"bin.{OLD}":
                real(path)
                raise FileNotFoundError(2, "gone", str(path))
            return real(path)

        with mock.patch.object(runner_versions, "_remove", side_effect=racing):
            lines = _run(base)
        assert any("failed" in ln and f"bin.{OLD}" in ln for ln in lines)

    def test_no_pinned_version_removes_nothing(self, base):
        assert _run(base, pinned=None) == []
        assert (base / ".cache" / f"actions-runner-linux-x64-{OLD}.tar.gz").exists()

    def test_no_base_dir_is_quiet(self, tmp_path):
        assert _run(tmp_path / "missing") == []

    def test_a_failed_removal_is_reported_and_the_rest_continue(self, base):
        _dir(base / f".shared-externals-{OLD}")
        real = runner_versions._remove

        def flaky(path):
            if path.name.endswith(".tar.gz"):
                raise PermissionError("denied")
            return real(path)

        with mock.patch.object(runner_versions, "_remove", side_effect=flaky):
            lines = _run(base)
        assert any("failed" in ln and "denied" in ln for ln in lines)
        assert not (base / f".shared-externals-{OLD}").exists()


class TestPinnedVersion:
    def test_reads_the_same_version_bash_does(self):
        r = subprocess.run(
            [
                "bash",
                "-c",
                f'. "{REPO / "_runner_version.sh"}" && echo "$RUNNER_VERSION"',
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        assert runner_versions.pinned_version() == r.stdout.strip()

    def test_a_missing_file_is_none(self, tmp_path):
        assert runner_versions.pinned_version(tmp_path / "nope.sh") is None


class TestOpenPaths:
    def test_maps_lines_give_their_paths(self):
        text = (
            "7f00-7f01 r-xp 00000000 08:01 123  /home/u/actions-runner/app-1/bin.2.338.2/libcoreclr.so\n"
            "7f02-7f03 rw-p 00000000 00:00 0 \n"
            "7f04-7f05 r--p 00000000 08:01 9  /usr/lib/libc.so.6 (deleted)\n"
            "7ff0-7ff1 rw-p 00000000 00:00 0  [stack]\n"
        )
        assert runner_versions._paths_from_maps(text) == [
            "/home/u/actions-runner/app-1/bin.2.338.2/libcoreclr.so",
            "/usr/lib/libc.so.6",
        ]

    def test_lsof_field_output_gives_its_paths(self):
        text = "p123\nftxt\nn/Users/u/actions-runner/.shared-externals-2.336.0/node20/bin/node\nfcwd\nn/Users/u\n"
        assert runner_versions._paths_from_lsof(text) == [
            "/Users/u/actions-runner/.shared-externals-2.336.0/node20/bin/node",
            "/Users/u",
        ]

    def test_lsof_with_no_paths_is_a_failure(self):
        result = subprocess.CompletedProcess([], 1, stdout="", stderr="")
        with (
            mock.patch.object(runner_versions.os.path, "isdir", return_value=False),
            mock.patch.object(runner_versions.subprocess, "run", return_value=result),
        ):
            with pytest.raises(OSError):
                runner_versions.open_paths()


class TestBusyDirs:
    def test_a_failed_or_empty_ps_raises(self):
        for rc, out in ((1, ""), (0, "")):
            result = subprocess.CompletedProcess([], rc, stdout=out, stderr="")
            with mock.patch.object(
                runner_versions.subprocess, "run", return_value=result
            ):
                with pytest.raises(OSError):
                    runner_versions.busy_dirs(base_dir=Path("/nonexistent"))

    def test_a_runner_with_a_worker_is_busy(self, tmp_path):
        rd = _runner(tmp_path, "app-1", live=LIVE)
        ps = f"/sbin/init\n{rd}/bin/Runner.Worker spawnclient 1 2\n"
        result = subprocess.CompletedProcess([], 0, stdout=ps, stderr="")
        with mock.patch.object(runner_versions.subprocess, "run", return_value=result):
            assert runner_versions.busy_dirs(base_dir=tmp_path) == {rd}


class TestUpdateHostWiring:
    def test_update_host_runs_it(self):
        assert "./runner_versions.py" in (REPO / "update-host.sh").read_text()

    def test_it_is_not_behind_the_disk_pressure_gate(self):
        text = (REPO / "update-host.sh").read_text()
        assert text.index("./runner_versions.py") < text.index("_disk_avail_gib=")


def test_runs_with_python_3_11_stdlib_only():
    # update-host.sh runs it with whatever 3.11+ it finds; no third-party imports.
    src = (REPO / "runner_versions.py").read_text()
    assert "import pytest" not in src
    assert os.access(REPO / "runner_versions.py", os.X_OK)
