"""Tests for docker_cache.py: maintenance keeps the Docker build cache under a
bound, and never while a runner on the host is busy.

Nothing in the fleet pruned the build cache, and repos whose jobs build images
add to it on every run: three Linux hosts measured 203, 157 and 65 GB, still
growing. The daemon's own garbage collection sizes its limit from the disk, so
on a large disk it lets the cache grow that far before reclaiming anything.

The plan is pure (no docker, no ps): it takes what the probes found and returns
the command to run, or None and the reason it runs nothing. run() is tested
with injected probes and an injected executor, so no test reaches a real docker
or the developer's own build cache.
"""

import importlib.util
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
spec = importlib.util.spec_from_file_location("docker_cache", REPO / "docker_cache.py")
docker_cache = importlib.util.module_from_spec(spec)
spec.loader.exec_module(docker_cache)

NEW = docker_cache.Engine(
    api_version="1.48", buildx_max_used_space=True, builder="default"
)


class PlanTest(unittest.TestCase):
    def test_a_current_engine_gets_a_bounded_buildx_prune(self):
        cmd, _ = docker_cache.plan(max_gib=40, engine=NEW)
        self.assertEqual(
            cmd,
            [
                "docker",
                "buildx",
                "prune",
                "--builder",
                "default",
                "--force",
                "--all",
                "--max-used-space",
                "40gb",
            ],
        )

    def test_the_prune_targets_the_builder_of_the_current_context(self):
        # On OrbStack the daemon's own builder is named after its context.
        engine = NEW._replace(builder="orbstack")
        cmd, _ = docker_cache.plan(max_gib=40, engine=engine)
        self.assertEqual(cmd[cmd.index("--builder") + 1], "orbstack")

    def test_a_newer_api_version_compares_numerically(self):
        engine = NEW._replace(api_version="1.57")
        cmd, _ = docker_cache.plan(max_gib=40, engine=engine)
        self.assertIn("--max-used-space", cmd)

    def test_an_engine_older_than_api_1_48_falls_back_to_keep_storage(self):
        # Before Engine 28 (API 1.48) the daemon's BuildKit has no
        # max-used-space: sent anyway it is ignored, and a prune with no
        # bound left removes all unused cache.
        engine = NEW._replace(api_version="1.47")
        cmd, _ = docker_cache.plan(max_gib=40, engine=engine)
        self.assertEqual(
            cmd,
            [
                "docker",
                "builder",
                "prune",
                "--force",
                "--all",
                "--keep-storage",
                "40gb",
            ],
        )

    def test_a_buildx_without_max_used_space_falls_back_to_keep_storage(self):
        engine = NEW._replace(buildx_max_used_space=False)
        cmd, _ = docker_cache.plan(max_gib=40, engine=engine)
        self.assertIn("--keep-storage", cmd)
        self.assertNotIn("--max-used-space", cmd)

    def test_no_reachable_daemon_runs_nothing(self):
        cmd, reason = docker_cache.plan(max_gib=40, engine=None)
        self.assertIsNone(cmd)
        self.assertIn("docker", reason)

    def test_a_bound_of_zero_turns_the_prune_off(self):
        cmd, reason = docker_cache.plan(max_gib=0, engine=NEW)
        self.assertIsNone(cmd)
        self.assertIn("off", reason)


class MaxGibTest(unittest.TestCase):
    def test_default_bound(self):
        self.assertEqual(docker_cache.max_gib({}), docker_cache.DEFAULT_MAX_GIB)
        self.assertEqual(docker_cache.DEFAULT_MAX_GIB, 40)

    def test_read_from_the_environment(self):
        self.assertEqual(docker_cache.max_gib({"CI_DOCKER_CACHE_MAX_GIB": "80"}), 80)

    def test_a_malformed_value_keeps_the_default(self):
        # A typo must not turn the bound off, or into "prune everything".
        for bad in ("", "lots", "-5", "1.5"):
            self.assertEqual(
                docker_cache.max_gib({"CI_DOCKER_CACHE_MAX_GIB": bad}),
                docker_cache.DEFAULT_MAX_GIB,
                bad,
            )


class RunTest(unittest.TestCase):
    def _run(
        self, *, busy, engine=NEW, output="Total:\t12.5GB\n", max_gib=40, verbose=False
    ):
        calls = {"probe": 0, "exec": []}

        def probe():
            calls["probe"] += 1
            return engine

        def execute(cmd):
            calls["exec"].append(cmd)
            return 0, output

        msg = docker_cache.run(
            max_gib=max_gib,
            any_busy=lambda: busy,
            probe=probe,
            execute=execute,
            verbose=verbose,
        )
        return msg, calls

    def test_idle_host_runs_the_bounded_prune(self):
        msg, calls = self._run(busy=False)
        self.assertEqual(len(calls["exec"]), 1)
        self.assertIn("--max-used-space", calls["exec"][0])
        self.assertIn("12.5GB", msg)

    def test_busy_host_skips_without_touching_docker(self):
        msg, calls = self._run(busy=True, verbose=True)
        self.assertEqual(calls["exec"], [])
        self.assertEqual(calls["probe"], 0)
        self.assertIn("busy", msg)

    def test_a_skip_is_quiet_unless_asked(self):
        # update-host.sh runs after every job; a line per busy skip would
        # flood update.log, which stays silent on a tick with nothing to do.
        msg, _ = self._run(busy=True)
        self.assertEqual(msg, "")

    def test_a_prune_that_reclaims_nothing_is_quiet(self):
        msg, calls = self._run(busy=False, output="Total:\t0B\n")
        self.assertEqual(len(calls["exec"]), 1)
        self.assertEqual(msg, "")

    def test_no_daemon_runs_nothing(self):
        msg, calls = self._run(busy=False, engine=None)
        self.assertEqual(calls["exec"], [])
        self.assertEqual(msg, "")

    def test_a_failed_prune_is_reported(self):
        calls = []

        def execute(cmd):
            calls.append(cmd)
            return 1, "Error response from daemon: boom\n"

        msg = docker_cache.run(
            max_gib=40, any_busy=lambda: False, probe=lambda: NEW, execute=execute
        )
        self.assertIn("failed", msg)
        self.assertIn("boom", msg)


class AnyRunnerBusyTest(unittest.TestCase):
    def test_any_busy_runner_counts_pool_runners_included(self):
        Runner = docker_cache.runner_fleet.Runner
        runners = [
            Runner(dir=Path("/r/app-1"), name="h-app-1", repo="o/app"),
            Runner(dir=Path("/r/app-ci-1"), name="h-app-ci-1", repo="o/app"),
        ]
        workers = ["/r/app-ci-1/bin/Runner.Worker spawnclient 1 2"]
        self.assertTrue(
            docker_cache.any_runner_busy(
                discover=lambda: runners, workers=lambda: workers
            )
        )

    def test_all_idle(self):
        Runner = docker_cache.runner_fleet.Runner
        runners = [Runner(dir=Path("/r/app-1"), name="h-app-1", repo="o/app")]
        self.assertFalse(
            docker_cache.any_runner_busy(discover=lambda: runners, workers=lambda: [])
        )

    def test_a_failed_check_reads_as_busy(self):
        def boom():
            raise OSError("no ps")

        self.assertTrue(docker_cache.any_runner_busy(discover=lambda: [], workers=boom))


class WorkerScanTest(unittest.TestCase):
    """A failed or empty `ps` must read as busy, not as "no workers"."""

    def _ps(self, rc, stdout):
        result = subprocess.CompletedProcess([], rc, stdout=stdout, stderr="")
        return mock.patch.object(docker_cache.subprocess, "run", return_value=result)

    def test_a_failed_ps_reads_as_busy(self):
        with self._ps(1, ""):
            self.assertTrue(docker_cache.any_runner_busy(discover=lambda: []))

    def test_an_empty_ps_reads_as_busy(self):
        with self._ps(0, ""):
            self.assertTrue(docker_cache.any_runner_busy(discover=lambda: []))

    def test_a_working_ps_with_no_workers_is_idle(self):
        Runner = docker_cache.runner_fleet.Runner
        runners = [Runner(dir=Path("/r/app-1"), name="h-app-1", repo="o/app")]
        with self._ps(0, "/sbin/init\nps -A -o command=\n"):
            self.assertFalse(docker_cache.any_runner_busy(discover=lambda: runners))


class ReclaimedTest(unittest.TestCase):
    def test_buildx_total(self):
        self.assertEqual(
            docker_cache._reclaimed("ID\tRECLAIMABLE\nTotal:\t3.2GB\n"), "3.2GB"
        )

    def test_classic_builder_total(self):
        # `docker builder prune` without buildx, the --keep-storage path.
        self.assertEqual(
            docker_cache._reclaimed("Total reclaimed space: 1.5GB\n"), "1.5GB"
        )

    def test_nothing_reclaimed(self):
        for out in ("Total:\t0B\n", "Total reclaimed space: 0B\n", ""):
            self.assertIsNone(docker_cache._reclaimed(out), out)


class ProbeTest(unittest.TestCase):
    def _probe(self, answers, which="/usr/bin/docker"):
        def fake(args, timeout=None):
            return answers[args[0]]

        with (
            mock.patch.object(docker_cache.shutil, "which", return_value=which),
            mock.patch.object(docker_cache, "_docker", side_effect=fake),
        ):
            return docker_cache.probe()

    HELP = "  --max-used-space bytes   Maximum amount\n"

    def test_reads_api_context_and_flag(self):
        engine = self._probe(
            {
                "version": (0, "1.48\n"),
                "context": (0, "orbstack\n"),
                "buildx": (0, self.HELP),
            }
        )
        self.assertEqual(engine, docker_cache.Engine("1.48", True, "orbstack"))

    def test_no_docker_on_path(self):
        self.assertIsNone(self._probe({}, which=None))

    def test_a_down_daemon_or_odd_version_is_none(self):
        for answer in ((1, "Cannot connect"), (0, "\n"), (0, "unknown\n")):
            self.assertIsNone(self._probe({"version": answer}), answer)

    def test_an_empty_context_falls_back_to_default(self):
        engine = self._probe(
            {"version": (0, "1.48\n"), "context": (1, ""), "buildx": (0, self.HELP)}
        )
        self.assertEqual(engine.builder, "default")

    def test_a_buildx_without_the_flag_or_missing(self):
        for answer in ((0, "  --keep-storage bytes\n"), (1, "not a docker command")):
            engine = self._probe(
                {
                    "version": (0, "1.48\n"),
                    "context": (0, "default\n"),
                    "buildx": answer,
                }
            )
            self.assertFalse(engine.buildx_max_used_space, answer)


class ExecuteTest(unittest.TestCase):
    def test_a_prune_that_times_out_is_reported_not_raised(self):
        err = subprocess.TimeoutExpired(["docker"], docker_cache.PRUNE_TIMEOUT)
        with mock.patch.object(docker_cache.subprocess, "run", side_effect=err):
            rc, out = docker_cache.execute(["docker", "buildx", "prune"])
        self.assertEqual(rc, 124)
        self.assertIn("timed out", out)


class UpdateHostWiringTest(unittest.TestCase):
    """update-host.sh runs the bound on every tick, not only under disk pressure."""

    def test_update_host_runs_docker_cache(self):
        text = (REPO / "update-host.sh").read_text()
        self.assertIn("./docker_cache.py", text)

    def test_it_is_not_behind_the_disk_pressure_gate(self):
        text = (REPO / "update-host.sh").read_text()
        self.assertLess(text.index("./docker_cache.py"), text.index("_disk_avail_gib="))


if __name__ == "__main__":
    unittest.main()
