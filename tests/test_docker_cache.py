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
import tempfile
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


GB = 10**9  # docker prints sizes in decimal units: "44.38GB"
GIB = 2**30  # the bound's "40gb" is read as GiB
HOUR = 3600
NOW = 1_800_000_000.0


class RunTest(unittest.TestCase):
    def _run(
        self,
        *,
        busy,
        engine=NEW,
        output="Total:\t12.5GB\n",
        rc=0,
        max_gib=40,
        verbose=False,
        sizes=(),
        state=None,
        now=NOW,
    ):
        calls = {"probe": 0, "exec": [], "measure": 0}
        sizes = list(sizes)

        def probe():
            calls["probe"] += 1
            return engine

        def execute(cmd):
            calls["exec"].append(cmd)
            return rc, output

        def measure():
            calls["measure"] += 1
            return sizes.pop(0) if sizes else None

        msg, new_state = docker_cache.run(
            max_gib=max_gib,
            any_busy=lambda: busy,
            probe=probe,
            execute=execute,
            measure=measure,
            state=state,
            now=now,
            verbose=verbose,
        )
        return msg, calls, new_state

    def test_idle_host_runs_the_bounded_prune(self):
        msg, calls, _ = self._run(busy=False)
        self.assertEqual(len(calls["exec"]), 1)
        self.assertIn("--max-used-space", calls["exec"][0])
        self.assertIn("reclaimed 11.6 GiB", msg)  # 12.5 GB

    def test_busy_host_skips_without_touching_docker(self):
        msg, calls, _ = self._run(busy=True, verbose=True)
        self.assertEqual(calls["exec"], [])
        self.assertEqual(calls["probe"], 0)
        self.assertEqual(calls["measure"], 0)
        self.assertIn("busy", msg)

    def test_a_skip_is_quiet_unless_asked(self):
        # update-host.sh runs after every job; a line per busy skip would
        # flood update.log, which stays silent on a tick with nothing to do.
        msg, _, _ = self._run(busy=True)
        self.assertEqual(msg, "")

    def test_a_prune_that_reclaims_nothing_is_quiet(self):
        msg, calls, _ = self._run(busy=False, output="Total:\t0B\n")
        self.assertEqual(len(calls["exec"]), 1)
        self.assertEqual(calls["measure"], 0)  # a quiet tick stays one call
        self.assertEqual(msg, "")

    def test_no_daemon_runs_nothing(self):
        msg, calls, _ = self._run(busy=False, engine=None)
        self.assertEqual(calls["exec"], [])
        self.assertEqual(msg, "")

    def test_a_failed_prune_is_reported(self):
        calls = []

        def execute(cmd):
            calls.append(cmd)
            return 1, "Error response from daemon: boom\n"

        msg, _ = docker_cache.run(
            max_gib=40, any_busy=lambda: False, probe=lambda: NEW, execute=execute
        )
        self.assertIn("failed", msg)
        self.assertIn("boom", msg)


class ReportedSizeTest(RunTest):
    """The line after a prune says what the cache measures now, in GiB.

    On one host the old line read "pruned to at most 40 GiB, reclaimed
    116.4GB" while `docker system df` right after showed 44.38GB: two units
    (docker prints decimal GB, the bound is GiB) and two totals (BuildKit
    stops once the records no image shares fit under the bound; docker system
    df adds up every record, shared ones included).
    """

    def test_sizes_are_in_gib_and_measured_after_the_prune(self):
        msg, calls, _ = self._run(
            busy=False, output="Total:\t116.4GB\n", sizes=[38 * GIB]
        )
        self.assertEqual(calls["measure"], 1)
        self.assertIn("reclaimed 108.4 GiB", msg)
        self.assertIn("now 38.0 GiB", msg)
        self.assertNotIn("at most", msg)

    def test_a_total_over_the_bound_after_a_full_prune_says_why(self):
        msg, _, _ = self._run(
            busy=False, output="Total:\t116.4GB\n", sizes=[int(44.38 * GB)]
        )
        self.assertIn("now 41.3 GiB", msg)
        self.assertIn("40 GiB", msg)
        self.assertIn("image", msg)

    def test_no_measurement_still_names_the_bound(self):
        msg, _, _ = self._run(busy=False, output="Total:\t116.4GB\n")
        self.assertIn("reclaimed 108.4 GiB", msg)
        self.assertIn("40 GiB", msg)
        self.assertNotIn("now", msg)

    def test_a_timed_out_prune_reports_progress_and_that_it_continues(self):
        # A 203.5 GB cache: the first prune hit the 30-minute limit at 45.48 GB.
        # BuildKit commits each removal, so the next tick carries on from there.
        msg, _, _ = self._run(
            busy=False,
            rc=124,
            output="timed out after 1800s",
            sizes=[int(45.48 * GB)],
        )
        self.assertIn("30-minute limit", msg)
        self.assertIn("now 42.4 GiB", msg)
        self.assertIn("next", msg)
        self.assertNotIn("failed", msg)


class BusyStreakTest(RunTest):
    """A host busy at every tick says so at most once a day, and prunes anyway.

    The prune runs only when no runner is busy, and skips quietly. On a host
    with many runners that is almost never idle, the cache could grow without
    bound and nothing in update.log said why.
    """

    def test_the_first_busy_tick_starts_the_streak(self):
        msg, calls, state = self._run(busy=True)
        self.assertEqual(msg, "")
        self.assertEqual(state["busy_since"], NOW)
        self.assertEqual(calls["probe"], 0)

    def test_a_streak_under_a_day_stays_quiet_and_untouched(self):
        state = {
            "busy_since": NOW - 23 * HOUR,
            "checked_at": None,
            "last_tick": NOW - 2 * HOUR,
        }
        msg, calls, new = self._run(busy=True, state=state, sizes=[200 * GIB])
        self.assertEqual(msg, "")
        self.assertEqual((calls["probe"], calls["measure"], calls["exec"]), (0, 0, []))
        self.assertEqual(new["busy_since"], NOW - 23 * HOUR)

    def test_a_day_of_busy_ticks_over_the_bound_prunes_anyway_and_says_so(self):
        # BuildKit never removes a record a running build uses.
        state = {
            "busy_since": NOW - 26 * HOUR,
            "checked_at": None,
            "last_tick": NOW - 2 * HOUR,
        }
        msg, calls, new = self._run(
            busy=True,
            state=state,
            output="Total:\t20GB\n",
            sizes=[60 * GIB, 41 * GIB],
        )
        self.assertEqual(len(calls["exec"]), 1)
        self.assertIn("60.0 GiB", msg)
        self.assertIn("26h", msg)
        self.assertIn("busy", msg)
        self.assertIn("now 41.0 GiB", msg)
        self.assertEqual(new["checked_at"], NOW)
        self.assertEqual(new["busy_since"], NOW - 26 * HOUR)

    def test_a_long_streak_under_the_bound_stays_quiet(self):
        state = {
            "busy_since": NOW - 30 * HOUR,
            "checked_at": None,
            "last_tick": NOW - 2 * HOUR,
        }
        msg, calls, new = self._run(busy=True, state=state, sizes=[30 * GIB])
        self.assertEqual(msg, "")
        self.assertEqual(calls["exec"], [])
        self.assertEqual(calls["measure"], 1)
        self.assertEqual(new["checked_at"], NOW)

    def test_the_check_runs_at_most_once_a_day(self):
        state = {
            "busy_since": NOW - 40 * HOUR,
            "checked_at": NOW - 14 * HOUR,
            "last_tick": NOW - 2 * HOUR,
        }
        msg, calls, new = self._run(busy=True, state=state, sizes=[200 * GIB])
        self.assertEqual(msg, "")
        self.assertEqual((calls["probe"], calls["measure"], calls["exec"]), (0, 0, []))
        self.assertEqual(new["checked_at"], NOW - 14 * HOUR)

    def test_and_again_a_day_later(self):
        state = {
            "busy_since": NOW - 50 * HOUR,
            "checked_at": NOW - 25 * HOUR,
            "last_tick": NOW - 2 * HOUR,
        }
        msg, calls, _ = self._run(busy=True, state=state, sizes=[200 * GIB])
        self.assertEqual(len(calls["exec"]), 1)
        self.assertIn("50h", msg)

    def test_a_forced_prune_that_reclaims_nothing_still_says_so(self):
        # Records an image shares count in docker system df's total but not
        # toward the bound; the once-a-day line says the prune found nothing.
        state = {
            "busy_since": NOW - 26 * HOUR,
            "checked_at": None,
            "last_tick": NOW - 2 * HOUR,
        }
        msg, _, _ = self._run(
            busy=True, state=state, output="Total:\t0B\n", sizes=[41 * GIB]
        )
        self.assertIn("reclaimed nothing", msg)
        self.assertIn("image", msg)  # why the total can stay over the bound

    def test_a_gap_between_ticks_starts_a_new_streak(self):
        # Asleep for two days after a busy tick: nothing saw the runners busy
        # in between, so the line must not claim 50h of busy ticks.
        state = {
            "busy_since": NOW - 50 * HOUR,
            "checked_at": None,
            "last_tick": NOW - 48 * HOUR,
        }
        msg, calls, new = self._run(busy=True, state=state, sizes=[200 * GIB])
        self.assertEqual(msg, "")
        self.assertEqual((calls["probe"], calls["exec"]), (0, []))
        self.assertEqual(new["busy_since"], NOW)
        self.assertEqual(new["last_tick"], NOW)

    def test_every_busy_tick_records_itself(self):
        state = {"busy_since": NOW - 5 * HOUR, "last_tick": NOW - 2 * HOUR}
        _, _, new = self._run(busy=True, state=state)
        self.assertEqual(new["busy_since"], NOW - 5 * HOUR)
        self.assertEqual(new["last_tick"], NOW)

    def test_a_forced_check_with_the_daemon_down_or_no_measure_is_quiet(self):
        state = {"busy_since": NOW - 26 * HOUR, "last_tick": NOW - 2 * HOUR}
        for engine, sizes in ((None, [200 * GIB]), (NEW, [])):
            msg, calls, new = self._run(
                busy=True, state=state, engine=engine, sizes=sizes
            )
            self.assertEqual(msg, "")
            self.assertEqual(calls["exec"], [])
            self.assertEqual(new["checked_at"], NOW)  # tries again a day later

    def test_a_forced_prune_that_times_out_says_both(self):
        state = {"busy_since": NOW - 26 * HOUR, "last_tick": NOW - 2 * HOUR}
        msg, _, _ = self._run(
            busy=True,
            state=state,
            rc=124,
            output="timed out after 1800s",
            sizes=[200 * GIB, 120 * GIB],
        )
        self.assertIn("pruned anyway", msg)
        self.assertIn("30-minute limit", msg)
        self.assertIn("now 120.0 GiB", msg)

    def test_an_idle_tick_ends_the_streak(self):
        state = {
            "busy_since": NOW - 30 * HOUR,
            "checked_at": NOW - 2 * HOUR,
            "last_tick": NOW - 2 * HOUR,
        }
        _, _, new = self._run(busy=False, state=state)
        self.assertEqual(new, {})

    def test_an_unreadable_state_starts_a_new_streak(self):
        bad_states = (
            {"busy_since": "soon"},
            {"busy_since": None},
            {"busy_since": True},
            "junk",
            None,
        )
        for bad in bad_states:
            _, _, new = self._run(busy=True, state=bad)
            self.assertEqual(new["busy_since"], NOW, bad)

    def test_a_bound_of_zero_never_measures(self):
        state = {
            "busy_since": NOW - 90 * HOUR,
            "checked_at": None,
            "last_tick": NOW - 2 * HOUR,
        }
        msg, calls, _ = self._run(busy=True, state=state, max_gib=0)
        self.assertEqual(msg, "")
        self.assertEqual((calls["probe"], calls["measure"]), (0, 0))


class StateFileTest(unittest.TestCase):
    def test_round_trip_and_a_missing_or_corrupt_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "docker-cache.state"
            with mock.patch.object(docker_cache, "STATE_FILE", path):
                self.assertEqual(docker_cache.load_state(), {})
                docker_cache.save_state({"busy_since": NOW, "checked_at": None})
                self.assertEqual(docker_cache.load_state()["busy_since"], NOW)
                path.write_text("{not json")
                self.assertEqual(docker_cache.load_state(), {})

    def test_a_write_failure_does_not_raise(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "docker-cache.state"
            with (
                mock.patch.object(docker_cache, "STATE_FILE", path),
                mock.patch.object(Path, "write_text", side_effect=OSError("ro")),
            ):
                docker_cache.save_state({"busy_since": NOW})


class SizeParseTest(unittest.TestCase):
    def test_docker_human_sizes(self):
        cases = {
            "44.38GB": 44.38e9,
            "116.4GB": 116.4e9,
            "0B": 0,
            "512MB": 512e6,
            "1.2TB": 1.2e12,
            "980kB": 980e3,
            "3GiB": 3 * GIB,
        }
        for text, want in cases.items():
            self.assertAlmostEqual(docker_cache._bytes(text), want, delta=1, msg=text)

    def test_unparseable(self):
        for text in ("", "N/A", "lots", None):
            self.assertIsNone(docker_cache._bytes(text), text)


class MeasureTest(unittest.TestCase):
    DF = (
        '{"Active":"2","Reclaimable":"1.2GB","Size":"3.4GB","TotalCount":"9",'
        '"Type":"Images"}\n'
        '{"Active":"0","Reclaimable":"40.1GB","Size":"44.38GB","TotalCount":"812",'
        '"Type":"Build Cache"}\n'
    )

    def _measure(self, answer):
        with mock.patch.object(docker_cache, "_docker", return_value=answer) as d:
            return docker_cache.measure(), d

    def test_reads_the_build_cache_row_read_only(self):
        size, d = self._measure((0, self.DF))
        self.assertAlmostEqual(size, 44.38e9, delta=1)
        args = d.call_args.args[0]
        self.assertEqual(args[:2], ["system", "df"])
        self.assertNotIn("prune", args)

    def test_a_failure_or_odd_output_is_none(self):
        for answer in ((1, ""), (0, "not json\n"), (0, '{"Type":"Images"}\n')):
            self.assertIsNone(self._measure(answer)[0], answer)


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
