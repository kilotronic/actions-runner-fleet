"""load-watchdog.py --hold: a host kept off new jobs while someone works on it.

Waiting for a busy host to be free by itself does not work: while jobs queue, a
runner gets its next one within seconds of the last. The runners here are
directories in a temp folder, and starting and stopping one is faked.
"""

import fcntl
import importlib.util
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Host:
    """Two main runners and one of a label-only pool, all online."""

    def __init__(self, base, monkeypatch):
        self.lw = _load("lw_hold", "load-watchdog.py")
        self.base = base
        for attr, name in (
            ("BASE_DIR", ""),
            ("STATE_FILE", "load-watchdog.state"),
            ("OPT_OUT_FILE", ".no-load-watchdog"),
            ("HOLD_FILE", ".hold"),
            ("LOG_FILE", "logs/load-watchdog.log"),
        ):
            monkeypatch.setattr(self.lw, attr, base / name if name else base)
        self.online, self.jobs, self.load = set(), {}, 0.1
        self.answers = True  # the service manager
        for name in ("app-1", "app-2", "app-gate-1"):
            (base / name).mkdir()
            (base / name / ".runner").write_text(
                json.dumps({"gitHubUrl": "https://github.com/acme/app"})
            )
            self.online.add(name)
        monkeypatch.setattr(
            self.lw, "service_active", lambda r: self.answers and r in self.online
        )
        monkeypatch.setattr(self.lw, "service_manager_answers", lambda: self.answers)
        monkeypatch.setattr(self.lw, "pause_service", self.pause)
        monkeypatch.setattr(self.lw, "resume_service", self.resume)
        monkeypatch.setattr(self.lw, "per_core_load", lambda: self.load)
        monkeypatch.setattr(self.lw, "_lid_watchdog_holds", lambda: False)
        monkeypatch.setattr(self.lw.runner_fleet, "worker_cmdlines", self.workers)
        monkeypatch.setattr(self.lw.time, "sleep", self.sleep)
        self.on_sleep = lambda: None

    def pause(self, rid):
        assert rid not in self.jobs, "a job under way must not be stopped"
        self.online.discard(rid)
        return True

    def resume(self, rid):
        self.online.add(rid)
        return True

    def workers(self):
        return [f"{self.base}/{r}/bin/Runner.Worker spawnclient" for r in self.jobs]

    def sleep(self, _seconds):
        self.on_sleep()


@pytest.fixture
def host(tmp_path, monkeypatch):
    return Host(tmp_path, monkeypatch)


def test_a_hold_takes_every_idle_runner_offline_the_pools_too(host):
    assert host.lw.hold(60) == 0
    assert host.online == set()


def test_a_hold_waits_for_the_job_under_way(host, capsys):
    host.jobs["app-1"] = "a job"
    host.on_sleep = lambda: host.jobs.clear()
    assert host.lw.hold(60) == 0
    assert host.online == set()
    assert "waiting for: app-1" in capsys.readouterr().out


def test_low_load_does_not_end_a_hold(host):
    host.lw.hold(60)
    host.lw.tick()
    assert host.online == set()


def test_a_runner_started_during_a_hold_goes_offline_again(host):
    host.lw.hold(60)
    host.online.add("app-2")
    host.lw.tick()
    assert host.online == set()


def test_release_brings_them_all_back(host):
    host.lw.hold(60)
    assert host.lw.release() == 0
    assert host.online == {"app-1", "app-2", "app-gate-1"}


def test_a_hold_ends_by_itself(host):
    host.lw.hold(60)
    (host.base / ".hold").write_text(str(int(time.time()) - 1))
    host.lw.tick()
    assert host.online == {"app-1", "app-2", "app-gate-1"}


def test_an_unreadable_hold_is_none(host):
    (host.base / ".hold").write_text("soon")
    assert host.lw.hold_until() is None


def test_a_hold_that_ends_before_the_job_does_says_so(host):
    host.jobs["app-1"] = "a long job"
    host.on_sleep = lambda: (host.base / ".hold").write_text("1")
    assert host.lw.hold(1) == 1


def test_a_host_that_opted_out_cannot_be_held(host):
    (host.base / ".no-load-watchdog").touch()
    assert host.lw.hold(60) == 1
    assert not (host.base / ".hold").exists()


def test_a_runner_stopped_before_an_interruption_comes_back(host, monkeypatch):
    """Ctrl-C or a dropped SSH session can land between two stops."""

    def stop_then_interrupt(rid):
        host.pause(rid)
        raise KeyboardInterrupt

    monkeypatch.setattr(host.lw, "pause_service", stop_then_interrupt)
    with pytest.raises(KeyboardInterrupt):
        host.lw.hold(60)
    assert len(host.online) == 2
    host.lw.release()
    assert host.online == {"app-1", "app-2", "app-gate-1"}


def test_a_service_manager_that_does_not_answer_is_not_a_free_host(host, capsys):
    """Under su or sudo there is no user bus, and every runner reads as offline."""
    host.answers = False
    assert host.lw.hold(60) == 1
    assert "held" not in capsys.readouterr().out
    assert not (host.base / ".hold").exists()


def test_a_job_outliving_its_service_is_waited_for(host):
    host.online.clear()
    host.jobs["app-1"] = "a job"
    waited = []
    host.on_sleep = lambda: (waited.append(1), host.jobs.clear())
    assert host.lw.hold(60) == 0
    assert waited


def test_maintenance_under_way_is_waited_for(host):
    """It read .hold before there was one, and can still start a runner."""
    lock = (host.base / ".update.lock").open("w")
    fcntl.flock(lock, fcntl.LOCK_EX)
    waited = []

    def finish():
        waited.append(1)
        host.online.add("app-1")  # its last act
        lock.close()

    host.on_sleep = finish
    assert host.lw.hold(60) == 0
    assert waited
    assert host.online == set()


def test_a_runner_slow_to_stop_comes_back(host, monkeypatch):
    """launchd answers "in progress" and shows the service until the runner has
    exited; starting it again fails until then."""
    leaving = set()

    def ask(rid):
        leaving.add(rid)
        return False

    monkeypatch.setattr(host.lw, "pause_service", ask)
    monkeypatch.setattr(host.lw, "resume_service", lambda rid: False)
    (host.base / ".hold").write_text(str(int(time.time()) + 600))
    host.lw.tick()
    assert leaving == {"app-1", "app-2", "app-gate-1"}
    host.lw.release()  # all three still on their way out
    host.online.clear()
    monkeypatch.setattr(host.lw, "resume_service", host.resume)
    host.lw.tick()
    assert host.online == {"app-1", "app-2", "app-gate-1"}


def test_a_runner_the_lid_watchdog_paused_stays_its_own(host):
    """In both lists, it would stay in the lid's while online, and the lid
    watchdog would never pause it again."""
    (host.base / "lid-watchdog.state").write_text('{"paused": ["app-1"]}')
    host.lw.hold(60)
    assert host.online == set()
    assert host.lw.load_state()[1] == ["app-2", "app-gate-1"]


def test_a_runner_online_again_is_not_listed_as_paused(host, monkeypatch):
    """A reboot starts every service; a listed one would escape load shedding."""
    host.lw.hold(60)
    host.online |= {"app-1", "app-2", "app-gate-1"}
    (host.base / ".hold").unlink()
    host.load = 1.0  # neither high nor low
    host.lw.tick()
    later = time.time() + host.lw.runner_fleet.ONLINE_AGAIN_SECONDS + 1
    monkeypatch.setattr(host.lw.time, "time", lambda: later)
    host.lw.tick()
    assert host.lw.load_state()[1] == []


def test_a_pool_comes_back_after_a_hold_whatever_the_load(host):
    """Load never takes a pool offline, so it must not keep one there."""
    host.lw.hold(60)
    host.load = 5.0
    host.lw.release()
    assert host.online == {"app-gate-1"}


def test_a_hold_has_no_dry_run(host, monkeypatch):
    monkeypatch.setattr("sys.argv", ["load-watchdog.py", "--hold", "60", "--dry-run"])
    with pytest.raises(SystemExit):
        host.lw.main()
    assert not (host.base / ".hold").exists()


@pytest.mark.parametrize(("offset", "runs"), [(3600, False), (-1, True)])
def test_maintenance_does_nothing_while_held(tmp_path, offset, runs):
    """It would start the runners again. Shown by whether it gets as far as its log folder."""
    base = tmp_path / "actions-runner"
    (tmp_path / "repo/.git").mkdir(parents=True)
    base.mkdir()
    (base / ".hold").write_text(f"{int(time.time()) + offset}\n")
    env = dict(
        os.environ, HOME=str(tmp_path), ACTIONS_RUNNER_REPO=str(tmp_path / "repo")
    )
    subprocess.run([ROOT / "update-host.sh"], env=env, check=True, timeout=60)
    assert (base / "logs").exists() is runs
