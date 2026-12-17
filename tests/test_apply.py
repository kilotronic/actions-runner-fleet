#!/usr/bin/env python3
"""Unit tests for apply.py's pure convergence core.

Run: python3 -m unittest test_apply

Only decide() is tested — it holds all the convergence policy (classify, target
D healthy registered, re-register dead, install shortfall, surgical idle removal,
blast-radius cap, gh-failure and no-auto-prune skips). The imperative execution
(gh queries, config.sh, service control) is I/O, verified by --dry-run on-host.
"""

import contextlib
import importlib.util
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

spec = importlib.util.spec_from_file_location(
    "apply", Path(__file__).resolve().parents[1] / "apply.py"
)
apply = importlib.util.module_from_spec(spec)
spec.loader.exec_module(apply)

HOST = "host-a"


def reg(n, status="online"):
    """A GitHub runner record for local dir `n` on HOST (name = HOST-n).

    Carries only registration-liveness fields (name, status) — busy/idle
    guarding is decided locally now (runner_fleet.is_busy via decide()'s
    busy_dirs), not from the GH API's own `busy` flag.
    """
    return {"name": f"{HOST}-{n}", "status": status}


class DecideTest(unittest.TestCase):
    def decide(self, desired, local_dirs, gh_runners, **kw):
        return apply.decide(desired, local_dirs, gh_runners, host=HOST, **kw)

    def test_in_sync_is_noop(self):
        p = self.decide(2, ["app-1", "app-2"], [reg("app-1"), reg("app-2")])
        self.assertEqual(p.to_reregister, [])
        self.assertEqual(p.to_install, 0)
        self.assertEqual(p.to_remove, [])
        self.assertEqual(p.to_cleanup, [])
        self.assertFalse(p.capped)

    def test_dead_runner_is_reregistered(self):
        # local dir exists but no GitHub registration → dead → re-register in place.
        p = self.decide(2, ["app-1", "app-2"], [reg("app-1")])
        self.assertEqual(p.to_reregister, ["app-2"])
        self.assertEqual(p.to_install, 0)
        self.assertEqual(p.to_remove, [])

    def test_paused_runner_is_healthy_not_dead(self):
        # A load-watchdog-paused runner is offline but STILL registered → healthy,
        # must NOT be re-registered (that would fight the watchdog).
        p = self.decide(1, ["app-1"], [reg("app-1", status="offline")])
        self.assertEqual(p.to_reregister, [])
        self.assertEqual(p.to_install, 0)
        self.assertEqual(p.to_remove, [])

    def test_shortfall_no_dead_installs(self):
        p = self.decide(3, ["app-1"], [reg("app-1")])
        self.assertEqual(p.to_reregister, [])
        self.assertEqual(p.to_install, 2)

    def test_shortfall_with_dead_reregisters_then_installs(self):
        # 1 healthy, 1 dead, want 3 → re-register the dead one, install 1 new.
        p = self.decide(3, ["app-1", "app-2"], [reg("app-1")])
        self.assertEqual(p.to_reregister, ["app-2"])
        self.assertEqual(p.to_install, 1)

    def test_excess_idle_is_surgically_removed_highest_index_first(self):
        p = self.decide(
            1,
            ["app-1", "app-2"],
            [reg("app-1"), reg("app-2")],
        )
        self.assertEqual(p.to_remove, ["app-2"])  # keep -1, drop highest idle
        self.assertEqual(p.to_reregister, [])
        self.assertEqual(p.to_install, 0)

    def test_busy_excess_is_never_removed(self):
        # want 1, have 2 healthy, but -2 is busy (process-based) → remove the
        # idle -1 instead.
        p = self.decide(
            1,
            ["app-1", "app-2"],
            [reg("app-1"), reg("app-2")],
            busy_dirs={"app-2"},
        )
        self.assertEqual(p.to_remove, ["app-1"])

    def test_all_excess_busy_removes_nothing(self):
        p = self.decide(
            1,
            ["app-1", "app-2"],
            [reg("app-1"), reg("app-2")],
            busy_dirs={"app-1", "app-2"},
        )
        self.assertEqual(p.to_remove, [])
        self.assertFalse(p.capped)

    def test_busy_excess_is_reported_as_deferred(self):
        # A busy runner over target is skipped, not in sync: the plan names it
        # so the run says it is waiting rather than claiming nothing to do.
        p = self.decide(0, ["app-1"], [reg("app-1")], busy_dirs={"app-1"})
        self.assertEqual(p.to_remove, [])
        self.assertEqual(p.deferred_busy, ["app-1"])

    def test_only_the_busy_shortfall_is_deferred(self):
        p = self.decide(
            0,
            ["app-1", "app-2", "app-3"],
            [reg("app-1"), reg("app-2"), reg("app-3")],
            busy_dirs={"app-3"},
        )
        self.assertEqual(p.to_remove, ["app-2", "app-1"])
        self.assertEqual(p.deferred_busy, ["app-3"])

    def test_busy_runner_within_target_is_not_deferred(self):
        p = self.decide(
            1,
            ["app-1", "app-2"],
            [reg("app-1"), reg("app-2")],
            busy_dirs={"app-2"},
        )
        self.assertEqual(p.deferred_busy, [])

    def test_no_auto_prune_defers_nothing(self):
        p = self.decide(
            0, ["app-1"], [reg("app-1")], busy_dirs={"app-1"}, allow_remove=False
        )
        self.assertEqual(p.deferred_busy, [])

    def test_blast_radius_cap_refuses_and_flags(self):
        # want 0, have 5 idle healthy → 5 removals > cap 2 → refuse all, flag capped.
        dirs = [f"app-{i}" for i in range(1, 6)]
        p = self.decide(0, dirs, [reg(d) for d in dirs])
        self.assertEqual(p.to_remove, [])
        self.assertTrue(p.capped)

    def test_cap_boundary_two_removals_allowed(self):
        dirs = [f"app-{i}" for i in range(1, 4)]  # 3 healthy
        p = self.decide(1, dirs, [reg(d) for d in dirs])  # remove 2
        self.assertEqual(p.to_remove, ["app-3", "app-2"])
        self.assertFalse(p.capped)

    def test_gh_unavailable_skips_everything(self):
        p = self.decide(3, ["app-1"], None)
        self.assertEqual(p.to_reregister, [])
        self.assertEqual(p.to_install, 0)
        self.assertEqual(p.to_remove, [])
        self.assertEqual(p.to_cleanup, [])
        self.assertFalse(p.capped)

    def test_no_auto_prune_keeps_adds_drops_removals(self):
        # allow_remove=False: re-register + install still planned; removals suppressed.
        p = self.decide(
            1,
            ["app-1", "app-2", "app-3"],
            [reg("app-1")],  # -2, -3 dead
            allow_remove=False,
        )
        self.assertEqual(p.to_reregister, [])  # 1 healthy already meets D=1
        self.assertEqual(p.to_install, 0)
        self.assertEqual(p.to_remove, [])
        self.assertEqual(
            p.to_cleanup, []
        )  # dead cleanup is a removal → also suppressed

    def test_no_auto_prune_keeps_idle_excess_healthy_runners(self):
        # want 1, have 2 idle healthy: without the marker app-2 would go; with it, nothing.
        dirs = ["app-1", "app-2"]
        self.assertEqual(
            self.decide(1, dirs, [reg(d) for d in dirs]).to_remove, ["app-2"]
        )
        p = self.decide(1, dirs, [reg(d) for d in dirs], allow_remove=False)
        self.assertEqual(p.to_remove, [])
        self.assertFalse(p.capped)

    def test_surplus_dead_dirs_are_cleaned_up(self):
        # 2 healthy meet D=2; a 3rd dir is dead cruft → cleanup, no reregister.
        p = self.decide(
            2,
            ["app-1", "app-2", "app-3"],
            [reg("app-1"), reg("app-2")],
        )
        self.assertEqual(p.to_reregister, [])
        self.assertEqual(p.to_install, 0)
        self.assertEqual(p.to_remove, [])
        self.assertEqual(p.to_cleanup, ["app-3"])

    def test_shortfall_uses_dead_then_cleans_extra_dead(self):
        # want 2, have 1 healthy + 3 dead → reregister 1 dead, clean the other 2.
        p = self.decide(
            2,
            ["app-1", "app-2", "app-3", "app-4"],
            [reg("app-1")],
        )
        self.assertEqual(p.to_reregister, ["app-2"])
        self.assertEqual(p.to_install, 0)
        self.assertEqual(sorted(p.to_cleanup), ["app-3", "app-4"])


class RemoveRunnerTest(unittest.TestCase):
    """remove_runner's fail-safe: a failed `config.sh remove` must NOT destroy
    local state (that would orphan the GitHub registration and, if a job just
    landed, kill it out from under the runner). Mocks all I/O — no real gh/service
    calls — but uses a real tempdir so the `(d / "config.sh").is_file()` guard
    sees a real file.
    """

    def _make_runner_dir(self, tmpdir, dirname):
        d = Path(tmpdir) / dirname
        d.mkdir(parents=True)
        (d / "config.sh").touch()
        return d

    def test_remove_runner_aborts_when_deregister_fails(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            dirname = "app-1"
            d = self._make_runner_dir(tmpdir, dirname)
            with (
                mock.patch.object(apply, "RUNNER_BASE", Path(tmpdir)),
                mock.patch.object(apply, "mint_token", return_value="tok"),
                mock.patch.object(apply, "run", return_value=1),
                mock.patch.object(apply, "_svc_stop_remove") as svc_stop_remove,
                mock.patch.object(apply.shutil, "rmtree") as rmtree,
            ):
                # remove_runner prints a diagnostic on this path (expected, useful
                # on-host) — swallow it here so `-v` test output stays pristine.
                with contextlib.redirect_stdout(io.StringIO()):
                    result = apply.remove_runner("owner/repo", dirname)

            self.assertFalse(result)
            svc_stop_remove.assert_not_called()
            rmtree.assert_not_called()
            self.assertTrue(d.exists())

    def test_remove_runner_completes_when_deregister_succeeds(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            dirname = "app-1"
            self._make_runner_dir(tmpdir, dirname)
            with (
                mock.patch.object(apply, "RUNNER_BASE", Path(tmpdir)),
                mock.patch.object(apply, "mint_token", return_value="tok"),
                mock.patch.object(apply, "run", return_value=0),
                mock.patch.object(apply, "_svc_stop_remove") as svc_stop_remove,
                mock.patch.object(apply.shutil, "rmtree") as rmtree,
            ):
                result = apply.remove_runner("owner/repo", dirname)

            self.assertTrue(result)
            svc_stop_remove.assert_called_once()
            rmtree.assert_called_once()


class ReregisterTest(unittest.TestCase):
    """reregister's fail-safe ordering: mint the token BEFORE touching local state,
    so a token failure never strips a dir it then can't re-register (the bug that
    left host-a's notes runners bare). And it must clear `.runner_migrated`,
    else config.sh --replace refuses with "already configured".
    """

    def _make_dir(self, tmpdir, dirname, files):
        d = Path(tmpdir) / dirname
        d.mkdir(parents=True)
        (d / "config.sh").touch()
        for f in files:
            (d / f).touch()
        return d

    def test_reregister_aborts_without_token_and_keeps_files(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            files = (
                ".runner",
                ".credentials",
                ".credentials_rsaparams",
                ".runner_migrated",
            )
            d = self._make_dir(tmpdir, "notes-1", files)
            with (
                mock.patch.object(apply, "RUNNER_BASE", Path(tmpdir)),
                mock.patch.object(apply, "mint_token", return_value=None),
                mock.patch.object(apply, "run") as run_cmd,
                mock.patch.object(apply, "_svc_restart") as svc_restart,
            ):
                with contextlib.redirect_stdout(io.StringIO()):
                    result = apply.reregister("owner/repo", "notes-1", "host-a")

            self.assertFalse(result)
            run_cmd.assert_not_called()  # never touched config.sh
            svc_restart.assert_not_called()
            for f in files:  # nothing stripped — the dir can still be retried
                self.assertTrue((d / f).exists(), f"{f} was stripped without a token")

    def test_reregister_clears_migrated_marker_and_configures(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            d = self._make_dir(tmpdir, "notes-1", (".runner", ".runner_migrated"))
            with (
                mock.patch.object(apply, "RUNNER_BASE", Path(tmpdir)),
                mock.patch.object(apply, "mint_token", return_value="tok"),
                mock.patch.object(apply, "run", return_value=0) as run_cmd,
                mock.patch.object(
                    apply, "_svc_restart", return_value=True
                ) as svc_restart,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                result = apply.reregister("owner/repo", "notes-1", "host-a")

            self.assertTrue(result)
            self.assertFalse((d / ".runner_migrated").exists())  # cleared
            self.assertFalse((d / ".runner").exists())
            run_cmd.assert_called_once()  # config.sh --replace ran
            svc_restart.assert_called_once()


class ApplyEnvRestartsTest(unittest.TestCase):
    """The .env-restart path must consult a FRESH busy check, not the run-start
    snapshot (main()'s `busy_dirs`): install_runners() for an earlier repo can
    take minutes, long enough for a dir to pick up a job in between. Unlike
    remove_runner() (config.sh remove is rejected server-side for a busy
    runner), _svc_restart() is an unconditional kill+relaunch with no such
    guard — restarting on stale busy state kills a runner mid-job.
    """

    def _make_env_dir(self, tmpdir, dirname, text="CI_SLOTS=1\n"):
        d = Path(tmpdir) / dirname
        d.mkdir()
        (d / ".env").write_text(text)
        return d

    def test_dir_that_became_busy_since_the_snapshot_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            dirname = "app-1"
            d = self._make_env_dir(tmpdir, dirname)
            with (
                mock.patch.object(apply, "RUNNER_BASE", Path(tmpdir)),
                mock.patch.object(apply, "_svc_restart") as svc_restart,
            ):
                # The run-start snapshot would have called this dir idle (it's
                # not even referenced here) — is_busy=True simulates the dir
                # having since picked up a job, which only a fresh check catches.
                failed = apply.apply_env_restarts(
                    [(dirname, "CI_SLOTS=2\n")],
                    reregistered=set(),
                    is_busy=lambda dn: True,
                )

            self.assertEqual(failed, 0)
            svc_restart.assert_not_called()  # no kill+relaunch of a busy runner
            self.assertEqual(
                (d / ".env").read_text(), "CI_SLOTS=1\n"
            )  # untouched: drift persists, next tick retries

    def test_dir_still_idle_is_written_and_restarted(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            dirname = "app-1"
            d = self._make_env_dir(tmpdir, dirname)
            with (
                mock.patch.object(apply, "RUNNER_BASE", Path(tmpdir)),
                mock.patch.object(
                    apply, "_svc_restart", return_value=True
                ) as svc_restart,
            ):
                failed = apply.apply_env_restarts(
                    [(dirname, "CI_SLOTS=2\n")],
                    reregistered=set(),
                    is_busy=lambda dn: False,
                )

            self.assertEqual(failed, 0)
            svc_restart.assert_called_once_with(dirname)
            self.assertEqual((d / ".env").read_text(), "CI_SLOTS=2\n")

    def test_just_reregistered_dir_skips_the_busy_check(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            dirname = "app-1"
            self._make_env_dir(tmpdir, dirname)
            checked = []

            def is_busy(dn):
                checked.append(dn)
                return True  # would skip the restart if actually consulted

            with (
                mock.patch.object(apply, "RUNNER_BASE", Path(tmpdir)),
                mock.patch.object(
                    apply, "_svc_restart", return_value=True
                ) as svc_restart,
            ):
                failed = apply.apply_env_restarts(
                    [(dirname, "CI_SLOTS=2\n")],
                    reregistered={dirname},
                    is_busy=is_busy,
                )

            self.assertEqual(failed, 0)
            self.assertEqual(checked, [])  # never consulted: just restarted, known idle
            svc_restart.assert_called_once_with(dirname)

    def test_restart_failure_is_counted_even_when_idle(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            dirname = "app-1"
            self._make_env_dir(tmpdir, dirname)
            with (
                mock.patch.object(apply, "RUNNER_BASE", Path(tmpdir)),
                mock.patch.object(apply, "_svc_restart", return_value=False),
            ):
                with contextlib.redirect_stdout(io.StringIO()):
                    failed = apply.apply_env_restarts(
                        [(dirname, "CI_SLOTS=2\n")],
                        reregistered=set(),
                        is_busy=lambda dn: False,
                    )

            self.assertEqual(failed, 1)


class DiscoverInstalledDirsTest(unittest.TestCase):
    """discover_installed_dirs finds installed-but-unregistered ("bare") dirs that
    discover_live can't classify, matched by name and anchored on the digit suffix.
    """

    def test_finds_bare_dirs_only(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            # bare: config.sh, no .runner → found
            (base / "notes-1").mkdir()
            (base / "notes-1" / "config.sh").touch()
            # registered: config.sh + .runner → discover_live's job, not found here
            (base / "notes-2").mkdir()
            (base / "notes-2" / "config.sh").touch()
            (base / "notes-2" / ".runner").touch()
            # different repo (digit anchor keeps -public out of "notes")
            (base / "notes-public-1").mkdir()
            (base / "notes-public-1" / "config.sh").touch()
            with mock.patch.object(apply, "RUNNER_BASE", base):
                self.assertEqual(apply.discover_installed_dirs("notes"), ["notes-1"])


class LoadDesiredTest(unittest.TestCase):
    def _load(self, toml_text, host="host-b"):
        with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as f:
            f.write(toml_text)
            path = Path(f.name)
        try:
            with mock.patch.object(apply, "CONFIG_FILE", path):
                return apply.load_desired(host)
        finally:
            path.unlink()

    def test_labels_parsed_and_not_treated_as_repo(self):
        counts, _, _, _, labels = self._load(
            '[hosts.host-b]\nlabels = ["bigmem"]\n"o/app" = 1\n'
        )
        self.assertEqual(labels, ("bigmem",))
        self.assertEqual(counts, {"o/app": 1})

    def test_labels_default_empty(self):
        _, _, _, _, labels = self._load('[hosts.host-b]\n"o/app" = 1\n')
        self.assertEqual(labels, ())

    def test_labels_reject_bad_values(self):
        for bad in ('labels = "bigmem"', "labels = [1]", 'labels = ["has space"]'):
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                self._load(f'[hosts.host-b]\n{bad}\n"o/app" = 1\n')

    def test_ci_slots_parsed_and_repos_intact(self):
        counts, ci_slots, _, _, _ = self._load(
            '[hosts.host-b]\nci_slots = 2\n"o/app" = 2\n'
        )
        self.assertEqual(counts, {"o/app": 2})
        self.assertEqual(ci_slots, 2)

    def test_ci_slots_absent_falls_back_to_formula(self):
        counts, ci_slots, _, _, _ = self._load('[hosts.host-b]\n"o/app" = 1\n')
        self.assertEqual(counts, {"o/app": 1})
        self.assertEqual(ci_slots, apply._default_ci_slots())

    def test_ci_slots_invalid_exits(self):
        with self.assertRaises(SystemExit):
            self._load('[hosts.host-b]\nci_slots = 0\n"o/app" = 1\n')

    def test_e2e_workers_parsed(self):
        counts, _, e2e, _, _ = self._load(
            '[hosts.host-b]\nci_slots = 2\ne2e_workers = 3\n"o/app" = 2\n'
        )
        self.assertEqual(counts, {"o/app": 2})
        self.assertEqual(e2e, 3)

    def test_e2e_workers_absent_is_none(self):
        _, _, e2e, _, _ = self._load('[hosts.host-b]\n"o/app" = 1\n')
        self.assertIsNone(e2e)

    def test_e2e_workers_invalid_exits(self):
        for bad in ("e2e_workers = 0", 'e2e_workers = "two"'):
            with self.assertRaises(SystemExit):
                self._load(f'[hosts.host-b]\n{bad}\n"o/app" = 1\n')

    def test_work_root_parsed_and_not_treated_as_repo(self):
        counts, _, _, work_root, _ = self._load(
            '[hosts.host-b]\nwork_root = "/Volumes/Dev/jason/runner-work"\n'
            '"o/app" = 1\n'
        )
        self.assertEqual(counts, {"o/app": 1})
        self.assertEqual(work_root, "/Volumes/Dev/jason/runner-work")

    def test_work_root_absent_is_none(self):
        _, _, _, work_root, _ = self._load('[hosts.host-b]\n"o/app" = 1\n')
        self.assertIsNone(work_root)

    def test_work_root_invalid_exits(self):
        for bad in ('work_root = "relative/path"', "work_root = 5"):
            with self.assertRaises(SystemExit):
                self._load(f'[hosts.host-b]\n{bad}\n"o/app" = 1\n')


class UpsertEnvTest(unittest.TestCase):
    BASE = "LANG=en_US.UTF-8\nCI_SLOTS=2\n"

    def test_no_change_returns_none(self):
        self.assertIsNone(apply.upsert_env(self.BASE, {"CI_SLOTS": "2"}))

    def test_value_change_rewrites_line_in_place(self):
        out = apply.upsert_env(self.BASE, {"CI_SLOTS": "4"})
        self.assertEqual(out, "LANG=en_US.UTF-8\nCI_SLOTS=4\n")

    def test_missing_key_is_appended(self):
        out = apply.upsert_env(self.BASE, {"E2E_WORKERS_OVERRIDE": "3"})
        self.assertEqual(out, self.BASE + "E2E_WORKERS_OVERRIDE=3\n")

    def test_none_value_is_unmanaged(self):
        # Neither rewrites an existing line nor appends a missing one.
        self.assertIsNone(
            apply.upsert_env(
                self.BASE, {"CI_SLOTS": None, "E2E_WORKERS_OVERRIDE": None}
            )
        )

    def test_unrelated_lines_and_prefix_keys_untouched(self):
        text = "MY_CI_SLOTS=9\nCI_SLOTS=1\n"
        out = apply.upsert_env(text, {"CI_SLOTS": "2"})
        self.assertEqual(out, "MY_CI_SLOTS=9\nCI_SLOTS=2\n")


class RunnerEnvUpdatesTest(unittest.TestCase):
    """What apply.py converges into each runner's .env.

    TMPDIR is the reason this is not gated: every repo's jobs write temp, and
    a shared /tmp that is a tmpfs gets exhausted by whatever leaks into it.
    """

    def test_tmpdir_is_converged_for_a_non_gated_repo(self):
        updates = apply.runner_env_updates(
            "app-1", ci_slots=2, e2e_workers=None, gated=False
        )
        self.assertEqual(updates["TMPDIR"], str(apply.RUNNER_BASE / "app-1" / "_tmp"))

    def test_a_non_gated_repo_does_not_get_the_gated_budget_keys(self):
        updates = apply.runner_env_updates(
            "app-1", ci_slots=2, e2e_workers=3, gated=False
        )
        self.assertNotIn("CI_SLOTS", updates)
        self.assertNotIn("E2E_WORKERS_OVERRIDE", updates)

    def test_tmpdir_is_per_runner_so_one_job_cannot_wipe_another(self):
        a = apply.runner_env_updates("app-1", ci_slots=1, e2e_workers=None, gated=True)
        b = apply.runner_env_updates("app-2", ci_slots=1, e2e_workers=None, gated=True)
        self.assertNotEqual(a["TMPDIR"], b["TMPDIR"])

    def test_a_gated_repo_keeps_its_budget_keys_alongside_tmpdir(self):
        updates = apply.runner_env_updates(
            "app-1", ci_slots=2, e2e_workers=3, gated=True
        )
        self.assertEqual(updates["CI_SLOTS"], "2")
        self.assertEqual(updates["E2E_WORKERS_OVERRIDE"], "3")
        self.assertIn("TMPDIR", updates)

    def test_unset_e2e_workers_stays_unmanaged(self):
        updates = apply.runner_env_updates(
            "app-1", ci_slots=2, e2e_workers=None, gated=True
        )
        self.assertIsNone(updates["E2E_WORKERS_OVERRIDE"])


class InstallRunnersEnvTest(unittest.TestCase):
    def _call_env(self, e2e_workers, work_root=None):
        with mock.patch.object(apply.subprocess, "call", return_value=0) as call:
            apply.install_runners("o/app", 2, 4, e2e_workers, work_root)
        return call.call_args.kwargs["env"]

    def test_exports_ci_slots_and_e2e_workers(self):
        env = self._call_env(3)
        self.assertEqual(env["CI_SLOTS"], "4")
        self.assertEqual(env["E2E_WORKERS_OVERRIDE"], "3")

    def test_omits_e2e_workers_when_unset(self):
        env = self._call_env(None)
        self.assertEqual(env["CI_SLOTS"], "4")
        self.assertNotIn("E2E_WORKERS_OVERRIDE", env)

    def test_exports_work_root_when_set(self):
        env = self._call_env(3, "/Volumes/Dev/jason/runner-work")
        self.assertEqual(env["WORK_ROOT"], "/Volumes/Dev/jason/runner-work")

    def test_exports_extra_labels_so_a_new_runner_registers_with_them(self):
        with mock.patch.object(apply.subprocess, "call", return_value=0) as call:
            apply.install_runners("o/app", 2, 4, None, None, ("gpu", "fast-disk"))
        self.assertEqual(call.call_args.kwargs["env"]["EXTRA_LABELS"], "gpu,fast-disk")

    def test_omits_extra_labels_when_none(self):
        with mock.patch.dict(apply.os.environ, {"EXTRA_LABELS": "stale"}):
            env = self._call_env(None, None)
        self.assertNotIn("EXTRA_LABELS", env)

    def test_omits_work_root_when_unset(self):
        # Even if the installing host's ambient env carries a stale WORK_ROOT,
        # a host without work_root must not leak it into the new runner.
        with mock.patch.dict(apply.os.environ, {"WORK_ROOT": "/stale"}):
            env = self._call_env(None, None)
        self.assertNotIn("WORK_ROOT", env)


class SyncConfigTest(unittest.TestCase):
    """apply.py is the single writer of installed hook files (issue #19: a
    hardcoded list in update-host.sh silently dropped a newly added hook).
    sync_config() must discover hooks/ dynamically — never a filename list —
    so a new hook file needs no code change anywhere to start syncing.
    """

    def _write(self, path, text="#!/bin/sh\necho hi\n"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def test_new_hook_file_is_synced_without_being_named_anywhere(self):
        # The whole point: this filename appears nowhere in apply.py or its tests.
        with (
            tempfile.TemporaryDirectory() as src,
            tempfile.TemporaryDirectory() as dest,
        ):
            self._write(Path(src) / "hooks" / "totally-new-hook.sh")
            with (
                mock.patch.object(apply, "SCRIPT_DIR", Path(src)),
                mock.patch.object(apply, "RUNNER_BASE", Path(dest)),
            ):
                with contextlib.redirect_stdout(io.StringIO()):
                    apply.sync_config()
            installed = Path(dest) / "hooks" / "totally-new-hook.sh"
            self.assertTrue(installed.is_file())
            self.assertEqual(installed.read_text(), "#!/bin/sh\necho hi\n")

    def test_installed_file_is_mode_755(self):
        with (
            tempfile.TemporaryDirectory() as src,
            tempfile.TemporaryDirectory() as dest,
        ):
            self._write(Path(src) / "hooks" / "job-started.sh")
            with (
                mock.patch.object(apply, "SCRIPT_DIR", Path(src)),
                mock.patch.object(apply, "RUNNER_BASE", Path(dest)),
            ):
                with contextlib.redirect_stdout(io.StringIO()):
                    apply.sync_config()
            mode = (Path(dest) / "hooks" / "job-started.sh").stat().st_mode & 0o777
            self.assertEqual(mode, 0o755)

    def test_linux_overlay_overrides_top_level_basename(self):
        with (
            tempfile.TemporaryDirectory() as src,
            tempfile.TemporaryDirectory() as dest,
        ):
            self._write(Path(src) / "hooks" / "job-started.sh", "mac-variant\n")
            self._write(
                Path(src) / "hooks" / "linux" / "job-started.sh", "linux-variant\n"
            )
            with (
                mock.patch.object(apply, "SCRIPT_DIR", Path(src)),
                mock.patch.object(apply, "RUNNER_BASE", Path(dest)),
                mock.patch.object(apply, "IS_MAC", False),
            ):
                with contextlib.redirect_stdout(io.StringIO()):
                    apply.sync_config()
            installed = Path(dest) / "hooks" / "job-started.sh"
            self.assertEqual(installed.read_text(), "linux-variant\n")

    def test_macos_ignores_linux_overlay_dir(self):
        with (
            tempfile.TemporaryDirectory() as src,
            tempfile.TemporaryDirectory() as dest,
        ):
            self._write(Path(src) / "hooks" / "job-started.sh", "mac-variant\n")
            self._write(
                Path(src) / "hooks" / "linux" / "job-started.sh", "linux-variant\n"
            )
            with (
                mock.patch.object(apply, "SCRIPT_DIR", Path(src)),
                mock.patch.object(apply, "RUNNER_BASE", Path(dest)),
                mock.patch.object(apply, "IS_MAC", True),
            ):
                with contextlib.redirect_stdout(io.StringIO()):
                    apply.sync_config()
            installed = Path(dest) / "hooks" / "job-started.sh"
            self.assertEqual(installed.read_text(), "mac-variant\n")

    def test_linux_only_hook_is_installed_under_its_own_basename(self):
        # hooks/linux/*.sh with no top-level counterpart still installs (not just
        # an override of an existing name).
        with (
            tempfile.TemporaryDirectory() as src,
            tempfile.TemporaryDirectory() as dest,
        ):
            self._write(Path(src) / "hooks" / "linux" / "only-linux.sh")
            with (
                mock.patch.object(apply, "SCRIPT_DIR", Path(src)),
                mock.patch.object(apply, "RUNNER_BASE", Path(dest)),
                mock.patch.object(apply, "IS_MAC", False),
            ):
                with contextlib.redirect_stdout(io.StringIO()):
                    apply.sync_config()
            self.assertTrue((Path(dest) / "hooks" / "only-linux.sh").is_file())

    def test_non_sh_files_are_ignored(self):
        with (
            tempfile.TemporaryDirectory() as src,
            tempfile.TemporaryDirectory() as dest,
        ):
            self._write(Path(src) / "hooks" / "job-started.sh")
            self._write(Path(src) / "hooks" / "README.md", "not a hook\n")
            with (
                mock.patch.object(apply, "SCRIPT_DIR", Path(src)),
                mock.patch.object(apply, "RUNNER_BASE", Path(dest)),
            ):
                with contextlib.redirect_stdout(io.StringIO()):
                    apply.sync_config()
            self.assertFalse((Path(dest) / "hooks" / "README.md").exists())

    def test_missing_source_hooks_dir_is_a_quiet_noop(self):
        with (
            tempfile.TemporaryDirectory() as src,
            tempfile.TemporaryDirectory() as dest,
        ):
            with (
                mock.patch.object(apply, "SCRIPT_DIR", Path(src)),
                mock.patch.object(apply, "RUNNER_BASE", Path(dest)),
            ):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    changed = apply.sync_config()
            self.assertEqual(changed, 0)
            self.assertEqual(out.getvalue(), "")

    def test_second_run_with_no_changes_is_silent(self):
        with (
            tempfile.TemporaryDirectory() as src,
            tempfile.TemporaryDirectory() as dest,
        ):
            self._write(Path(src) / "hooks" / "job-started.sh")
            with (
                mock.patch.object(apply, "SCRIPT_DIR", Path(src)),
                mock.patch.object(apply, "RUNNER_BASE", Path(dest)),
            ):
                with contextlib.redirect_stdout(io.StringIO()):
                    apply.sync_config()  # first run installs it
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    changed = apply.sync_config()
            self.assertEqual(changed, 0)
            self.assertEqual(out.getvalue(), "")

    def test_changed_content_is_rewritten_and_reported(self):
        with (
            tempfile.TemporaryDirectory() as src,
            tempfile.TemporaryDirectory() as dest,
        ):
            self._write(Path(src) / "hooks" / "job-started.sh", "v1\n")
            with (
                mock.patch.object(apply, "SCRIPT_DIR", Path(src)),
                mock.patch.object(apply, "RUNNER_BASE", Path(dest)),
            ):
                with contextlib.redirect_stdout(io.StringIO()):
                    apply.sync_config()  # first run installs it
                self._write(Path(src) / "hooks" / "job-started.sh", "v2\n")
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    changed = apply.sync_config()
            self.assertEqual(changed, 1)
            self.assertIn("job-started.sh", out.getvalue())
            self.assertEqual(
                (Path(dest) / "hooks" / "job-started.sh").read_text(), "v2\n"
            )


class ClampTest(unittest.TestCase):
    def test_gated_repo_over_slots_is_clamped(self):
        self.assertEqual(apply.clamp_to_slots("app", 4, 2, gated=("app",)), (2, True))

    def test_gated_repo_at_or_below_slots_untouched(self):
        self.assertEqual(apply.clamp_to_slots("app", 2, 2, gated=("app",)), (2, False))
        self.assertEqual(apply.clamp_to_slots("app", 1, 2, gated=("app",)), (1, False))

    def test_ungated_repo_never_clamped(self):
        self.assertEqual(apply.clamp_to_slots("docs", 4, 2, gated=("app",)), (4, False))

    def test_empty_gated_list_never_clamps(self):
        self.assertEqual(apply.clamp_to_slots("app", 4, 2), (4, False))


if __name__ == "__main__":
    unittest.main()


class ConvergeLabelsTest(unittest.TestCase):
    """Labels converge over the API, not at registration.

    This is the whole point of the function: apply.py only re-registers DEAD
    runners, so a healthy runner would otherwise keep its original label set
    forever and adding a label to runners.toml would silently require an
    uninstall/reinstall of the fleet.
    """

    def _runner(self, name, rid, labels):
        return {"name": name, "id": rid, "status": "online", "labels": labels}

    def test_adds_only_the_missing_label(self):
        gh = [
            self._runner("h-app-1", 7, ["self-hosted", "macOS"]),
            self._runner("h-app-2", 8, ["self-hosted", "bigmem"]),
        ]
        with mock.patch.object(apply, "_run", return_value=0) as r:
            n = apply.converge_labels("o/app", gh, ("bigmem",))
        self.assertEqual(n, 1)
        self.assertEqual(r.call_count, 1)
        cmd = r.call_args[0][0]
        self.assertIn("repos/o/app/actions/runners/7/labels", cmd)
        self.assertIn("labels[]=bigmem", cmd)

    def test_noop_when_all_present(self):
        gh = [self._runner("h-app-1", 7, ["self-hosted", "bigmem"])]
        with mock.patch.object(apply, "_run", return_value=0) as r:
            self.assertEqual(apply.converge_labels("o/p", gh, ("bigmem",)), 0)
        r.assert_not_called()

    def test_noop_without_extra_labels(self):
        gh = [self._runner("h-app-1", 7, ["self-hosted"])]
        with mock.patch.object(apply, "_run", return_value=0) as r:
            self.assertEqual(apply.converge_labels("o/p", gh, ()), 0)
        r.assert_not_called()

    def test_gh_failure_is_not_fatal(self):
        """A failed add is reported and skipped — the next tick retries."""
        gh = [self._runner("h-app-1", 7, ["self-hosted"])]
        with mock.patch.object(apply, "_run", return_value=1):
            self.assertEqual(apply.converge_labels("o/p", gh, ("bigmem",)), 0)

    def test_never_removes_an_unexpected_label(self):
        """Additive only: a hand-added label is somebody's deliberate act."""
        gh = [self._runner("h-app-1", 7, ["self-hosted", "bigmem", "manual"])]
        with mock.patch.object(apply, "_run", return_value=0) as r:
            self.assertEqual(apply.converge_labels("o/p", gh, ("bigmem",)), 0)
        r.assert_not_called()


class HungDirsTest(unittest.TestCase):
    """The hung-listener signal: offline on GitHub while running here and idle.

    A listener that wedges instead of exiting defeats launchd KeepAlive and
    systemd Restart= alike (both key off process exit), so nothing noticed a
    runner sitting dead for ten days. These tests pin the guards that keep the
    fix from bouncing runners that are merely busy, deliberately paused, or not
    running at all.
    """

    def hung(self, gh, local_dirs, running=True, **kw):
        return apply.hung_dirs(
            gh,
            local_dirs,
            host=HOST,
            service_running=kw.pop("service_running", lambda d: running),
            **kw,
        )

    def test_offline_running_and_idle_is_hung(self):
        gh = [reg("app-1", status="offline")]
        self.assertEqual(self.hung(gh, ["app-1"]), ["app-1"])

    def test_online_runner_is_healthy(self):
        gh = [reg("app-1", status="online")]
        self.assertEqual(self.hung(gh, ["app-1"]), [])

    def test_busy_runner_is_never_hung(self):
        """A live Runner.Worker means it is working; an offline status against
        that is a GitHub-side blip, and a restart would abort a real job."""
        gh = [reg("app-1", status="offline")]
        self.assertEqual(self.hung(gh, ["app-1"], busy_dirs={"app-1"}), [])

    def test_load_watchdog_paused_runner_is_left_alone(self):
        """The watchdog stops services on purpose — offline is the goal, not a
        fault. Restarting here would fight it every tick."""
        gh = [reg("app-1", status="offline")]
        self.assertEqual(self.hung(gh, ["app-1"], paused_dirs={"app-1"}), [])

    def test_stopped_service_is_not_hung(self):
        """Nothing is running to be wedged; someone stopped it deliberately."""
        gh = [reg("app-1", status="offline")]
        self.assertEqual(self.hung(gh, ["app-1"], running=False), [])

    def test_unregistered_dir_is_decides_problem_not_ours(self):
        """No registration at all is the sleep-deregistration case that
        decide() re-registers — not a hung listener."""
        self.assertEqual(self.hung([], ["app-1"]), [])

    def test_gh_failure_yields_nothing(self):
        """Same skip contract as decide(): no GitHub side, no mismatch."""
        self.assertEqual(self.hung(None, ["app-1"]), [])

    def test_service_is_not_probed_when_nothing_is_offline(self):
        """service_running shells out per dir and apply.py runs on every
        job-completed hook, so the common (all-healthy) case must cost nothing."""
        probe = mock.Mock(return_value=True)
        gh = [reg("app-1"), reg("app-2")]
        self.hung(gh, ["app-1", "app-2"], service_running=probe)
        probe.assert_not_called()

    def test_results_are_ordered_by_runner_index(self):
        gh = [reg(f"app-{i}", status="offline") for i in (10, 2, 1)]
        self.assertEqual(
            self.hung(gh, ["app-10", "app-2", "app-1"]),
            ["app-1", "app-2", "app-10"],
        )


class DebounceHungTest(unittest.TestCase):
    """Elapsed time gates the restart, not a run count: apply.py runs on every
    job-completed hook as well as the 2h timer, so "seen twice in a row" can be
    two passes seconds apart."""

    GRACE = apply.HUNG_GRACE_SECONDS

    def test_first_sighting_records_but_does_not_act(self):
        act, seen = apply.debounce_hung(1000.0, {}, {"app-1"}, {"app-1"})
        self.assertEqual(act, [])
        self.assertEqual(seen, {"app-1": 1000.0})

    def test_still_hung_inside_the_grace_window_keeps_waiting(self):
        act, seen = apply.debounce_hung(
            1000.0 + self.GRACE - 1,
            {"app-1": 1000.0},
            {"app-1"},
            {"app-1"},
        )
        self.assertEqual(act, [])
        self.assertEqual(seen, {"app-1": 1000.0})  # clock keeps running

    def test_still_hung_after_the_grace_window_restarts(self):
        act, seen = apply.debounce_hung(
            1000.0 + self.GRACE,
            {"app-1": 1000.0},
            {"app-1"},
            {"app-1"},
        )
        self.assertEqual(act, ["app-1"])
        self.assertEqual(seen, {})  # cleared: next pass re-arms a full grace

    def test_recovered_runner_is_forgotten(self):
        """Evaluated and no longer hung → the clock resets, so a runner that
        flaps offline briefly never accumulates its way to a restart."""
        act, seen = apply.debounce_hung(9999.0, {"app-1": 1000.0}, set(), {"app-1"})
        self.assertEqual(act, [])
        self.assertEqual(seen, {})

    def test_unevaluated_runner_keeps_its_clock(self):
        """Its repo's gh query failed, so we have no evidence either way.
        Clearing would restart the grace clock forever on a flaky-gh host."""
        act, seen = apply.debounce_hung(9999.0, {"app-1": 1000.0}, set(), set())
        self.assertEqual(act, [])
        self.assertEqual(seen, {"app-1": 1000.0})

    def test_removed_runner_dir_loses_its_clock(self):
        """Runner dir names are reused (remove app-2, install a new one
        under the same name). An inherited timestamp would make the new runner
        restart on its first sighting, skipping the grace window entirely."""
        act, seen = apply.debounce_hung(
            9999.0, {"app-2": 1000.0}, set(), set(), known={"app-1"}
        )
        self.assertEqual(act, [])
        self.assertEqual(seen, {})

    def test_existing_but_unevaluated_dir_still_keeps_its_clock(self):
        """`known` prunes what is GONE; it must not undo the flaky-gh carry-forward
        for a dir that is still installed."""
        act, seen = apply.debounce_hung(
            9999.0,
            {"app-1": 1000.0},
            set(),
            set(),
            known={"app-1"},
        )
        self.assertEqual(act, [])
        self.assertEqual(seen, {"app-1": 1000.0})

    def test_restart_is_bounded_to_one_per_grace_period(self):
        """A runner that cannot be revived bounces every grace period and says
        so in the log — it does not spin in a tight relaunch loop."""
        now = 1000.0 + self.GRACE
        act, seen = apply.debounce_hung(now, {"app-1": 1000.0}, {"app-1"}, {"app-1"})
        self.assertEqual(act, ["app-1"])
        # Next pass, one second later: still hung, but the clock restarted.
        act2, seen2 = apply.debounce_hung(now + 1, seen, {"app-1"}, {"app-1"})
        self.assertEqual(act2, [])
        self.assertEqual(seen2, {"app-1": now + 1})


class ApplyHungRestartsTest(unittest.TestCase):
    def test_dir_that_became_busy_is_not_restarted(self):
        """_svc_restart is an unconditional kill+relaunch with no server-side
        busy guard, and this runs at the end of a pass that may have spent
        minutes installing runners."""
        with mock.patch.object(apply, "_svc_restart") as svc_restart:
            failed = apply.apply_hung_restarts(["app-1"], is_busy=lambda dn: True)
        self.assertEqual(failed, 0)
        svc_restart.assert_not_called()

    def test_idle_dir_is_restarted(self):
        with mock.patch.object(apply, "_svc_restart", return_value=True) as svc_restart:
            with contextlib.redirect_stdout(io.StringIO()):
                failed = apply.apply_hung_restarts(["app-1"], is_busy=lambda dn: False)
        self.assertEqual(failed, 0)
        svc_restart.assert_called_once_with("app-1")

    def test_failed_restart_is_counted(self):
        with mock.patch.object(apply, "_svc_restart", return_value=False):
            with contextlib.redirect_stdout(io.StringIO()):
                failed = apply.apply_hung_restarts(["app-1"], is_busy=lambda dn: False)
        self.assertEqual(failed, 1)


class HealthStateTest(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock.patch.object(
                apply, "HEALTH_STATE_FILE", Path(tmpdir) / "runner-health.state"
            ):
                apply.save_health_state({"app-1": 1000.4})
                self.assertEqual(apply.load_health_state(), {"app-1": 1000.0})

    def test_missing_or_corrupt_state_reads_as_empty(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "runner-health.state"
            with mock.patch.object(apply, "HEALTH_STATE_FILE", path):
                self.assertEqual(apply.load_health_state(), {})
                path.write_text("{not json")
                self.assertEqual(apply.load_health_state(), {})

    def test_load_watchdog_paused_is_read_from_its_state_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            (Path(tmpdir) / "load-watchdog.state").write_text(
                '{"high_ticks": 3, "paused": ["app-2"]}'
            )
            with mock.patch.object(apply, "RUNNER_BASE", Path(tmpdir)):
                self.assertEqual(apply.load_watchdog_paused(), {"app-2"})

    def test_lid_watchdog_paused_counts_too(self):
        """A laptop with the lid shut parks runners via lid-watchdog alone —
        nothing lands in load-watchdog.state, so reading only that file would
        treat every parked runner on a closed laptop as a hung listener."""
        with tempfile.TemporaryDirectory() as tmpdir:
            (Path(tmpdir) / "lid-watchdog.state").write_text(
                '{"paused": ["app-1", "notes-1"]}'
            )
            with mock.patch.object(apply, "RUNNER_BASE", Path(tmpdir)):
                self.assertEqual(apply.load_watchdog_paused(), {"app-1", "notes-1"})

    def test_both_watchdog_state_files_are_unioned(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            (Path(tmpdir) / "load-watchdog.state").write_text('{"paused": ["a-1"]}')
            (Path(tmpdir) / "lid-watchdog.state").write_text('{"paused": ["b-1"]}')
            with mock.patch.object(apply, "RUNNER_BASE", Path(tmpdir)):
                self.assertEqual(apply.load_watchdog_paused(), {"a-1", "b-1"})

    def test_one_corrupt_state_file_does_not_hide_the_other(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            (Path(tmpdir) / "load-watchdog.state").write_text("{not json")
            (Path(tmpdir) / "lid-watchdog.state").write_text('{"paused": ["b-1"]}')
            with mock.patch.object(apply, "RUNNER_BASE", Path(tmpdir)):
                self.assertEqual(apply.load_watchdog_paused(), {"b-1"})

    def test_load_watchdog_paused_fails_open_when_unreadable(self):
        """Safe only because hung_dirs' service_running probe already excludes a
        paused runner (its service is stopped) — this is the belt to that braces."""
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock.patch.object(apply, "RUNNER_BASE", Path(tmpdir)):
                self.assertEqual(apply.load_watchdog_paused(), set())


class RunRedactsTokensTest(unittest.TestCase):
    """run() echoes each command into update.log. A registration or removal
    token there is usable by anyone who can read the log until it expires."""

    def _printed(self, cmd):
        out = io.StringIO()
        with (
            mock.patch.object(apply.subprocess, "call", return_value=0) as call,
            contextlib.redirect_stdout(out),
        ):
            apply.run(cmd)
        return out.getvalue(), call

    def test_token_value_is_not_printed_but_is_still_passed(self):
        cmd = ["config.sh", "remove", "--token", "AAM5SECRETTOKEN"]
        printed, call = self._printed(cmd)
        self.assertNotIn("AAM5SECRETTOKEN", printed)
        self.assertIn("--token ***", printed)
        call.assert_called_once_with(cmd)

    def test_equals_form_is_redacted_too(self):
        printed, _ = self._printed(["config.sh", "--token=AAM5SECRETTOKEN"])
        self.assertNotIn("AAM5SECRETTOKEN", printed)
        self.assertIn("--token=***", printed)

    def test_command_without_a_token_is_printed_unchanged(self):
        printed, _ = self._printed(["install.sh", "owner/repo", "2"])
        self.assertIn("$ install.sh owner/repo 2", printed)


class ReregisterLabelsTest(unittest.TestCase):
    """The runner applies self-hosted, its OS and its real architecture as
    default labels itself. reregister used to pass them hardcoded, tagging every
    Linux runner X64 — a wrong custom label on an ARM machine."""

    def _argv(self, extra_labels):
        with tempfile.TemporaryDirectory() as tmpdir:
            d = Path(tmpdir) / "notes-1"
            d.mkdir()
            (d / "config.sh").touch()
            with (
                mock.patch.object(apply, "RUNNER_BASE", Path(tmpdir)),
                mock.patch.object(apply, "mint_token", return_value="tok"),
                mock.patch.object(apply, "run", return_value=0) as run_cmd,
                mock.patch.object(apply, "_svc_restart", return_value=True),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                apply.reregister(
                    "owner/repo", "notes-1", "host-a", extra_labels=extra_labels
                )
            return run_cmd.call_args[0][0]

    def test_no_os_or_arch_labels_are_passed(self):
        argv = self._argv(())
        self.assertNotIn("--labels", argv)
        self.assertFalse(
            any(
                "self-hosted" in a or a in ("X64", "ARM64", "Linux", "macOS")
                for a in argv
            )
        )

    def test_extra_labels_are_the_only_custom_labels(self):
        argv = self._argv(("bigmem",))
        self.assertEqual(argv[argv.index("--labels") + 1], "bigmem")


# ── Label-only pools ──────────────────────────────────────────────────────────


class ConvergenceTargetsTest(unittest.TestCase):
    """A repo's main pool and its label-only pools converge as separate
    targets, and a dir is only ever counted in the one it belongs to."""

    def test_pool_dirs_are_kept_out_of_the_main_pool_and_vice_versa(self):
        live = {"o/app": ["app-1", "app-2", "app-gate-1"]}
        targets = apply.convergence_targets({"o/app": 2}, {"o/app": {"gate": 1}}, live)
        self.assertEqual(
            targets,
            [
                ("o/app", None, 2, ["app-1", "app-2"]),
                ("o/app", "gate", 1, ["app-gate-1"]),
            ],
        )

    def test_a_pool_dropped_from_config_drains(self):
        targets = apply.convergence_targets(
            {"o/app": 1}, {}, {"o/app": ["app-1", "app-gate-1"]}
        )
        self.assertIn(("o/app", "gate", 0, ["app-gate-1"]), targets)
        self.assertIn(("o/app", None, 1, ["app-1"]), targets)

    def test_a_pool_only_repo_does_not_drain_its_main_pool_twice(self):
        targets = apply.convergence_targets({}, {"o/app": {"gate": 2}}, {})
        self.assertEqual(targets, [("o/app", "gate", 2, [])])

    def test_a_main_pool_count_never_moves_to_a_pool(self):
        # Every main dir counts toward the main target, so decide() on the pool
        # sees an empty pool and installs, rather than adopting main runners.
        targets = apply.convergence_targets(
            {"o/app": 2}, {"o/app": {"gate": 1}}, {"o/app": ["app-1", "app-2"]}
        )
        self.assertIn(("o/app", "gate", 1, []), targets)


class PoolRunnersTest(unittest.TestCase):
    """GitHub lists every runner on the repo; the main pool's and each label-only
    pool's registrations are split by name, so neither counts, removes, or
    relabels the other's runners."""

    GH = [
        {"name": "host-a-app-1", "status": "online"},
        {"name": "host-a-app-gate-1", "status": "online"},
        {"name": "host-a-app-2", "status": "offline"},
        {"name": "host-a-app-gate-2", "status": "online"},
    ]

    def test_main_pool_excludes_pool_registrations(self):
        names = [r["name"] for r in apply.pool_runners(self.GH, "host-a", "app", None)]
        self.assertEqual(names, ["host-a-app-1", "host-a-app-2"])

    def test_pool_gets_only_its_own_registrations(self):
        names = [
            r["name"] for r in apply.pool_runners(self.GH, "host-a", "app", "gate")
        ]
        self.assertEqual(names, ["host-a-app-gate-1", "host-a-app-gate-2"])

    def test_gh_failure_stays_none(self):
        self.assertIsNone(apply.pool_runners(None, "host-a", "app", "gate"))

    def test_host_labels_never_reach_pool_runners(self):
        gh = [
            {"name": "h-app-1", "id": 1, "status": "online", "labels": ["self-hosted"]},
            {"name": "h-app-gate-1", "id": 2, "status": "online", "labels": ["gate"]},
        ]
        with mock.patch.object(apply, "_run", return_value=0) as r:
            apply.converge_labels(
                "o/app", apply.pool_runners(gh, "h", "app", None), ("bigmem",)
            )
        self.assertEqual(r.call_count, 1)
        self.assertIn("repos/o/app/actions/runners/1/labels", r.call_args[0][0])


class PoolInstalledDirsTest(unittest.TestCase):
    def test_bare_dirs_split_between_main_and_pool(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir)
            for name in ("app-1", "app-gate-1", "app-gate-x-1"):
                (base / name).mkdir()
                (base / name / "config.sh").touch()
            with mock.patch.object(apply, "RUNNER_BASE", base):
                self.assertEqual(apply.discover_installed_dirs("app"), ["app-1"])
                self.assertEqual(
                    apply.discover_installed_dirs("app", "gate"), ["app-gate-1"]
                )


class PoolInstallTest(unittest.TestCase):
    """A pool runner must not carry the host's CI budget: a job that reads
    CI_SLOTS from its runner's environment would take one of the heavy slots."""

    def test_pool_install_names_the_pool_and_drops_the_budget(self):
        ambient = {"CI_SLOTS": "2", "E2E_WORKERS_OVERRIDE": "3", "EXTRA_LABELS": "x"}
        with (
            mock.patch.dict(apply.os.environ, ambient),
            mock.patch.object(apply.subprocess, "call", return_value=0) as call,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            apply.install_runners("o/app", 1, 4, 3, None, ("bigmem",), pool="gate")
        env = call.call_args.kwargs["env"]
        self.assertEqual(env["POOL_LABEL"], "gate")
        for key in ("CI_SLOTS", "E2E_WORKERS_OVERRIDE", "EXTRA_LABELS"):
            self.assertNotIn(key, env)

    def test_main_install_never_inherits_a_pool_label(self):
        with (
            mock.patch.dict(apply.os.environ, {"POOL_LABEL": "gate"}),
            mock.patch.object(apply.subprocess, "call", return_value=0) as call,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            apply.install_runners("o/app", 1, 4, None)
        self.assertNotIn("POOL_LABEL", call.call_args.kwargs["env"])


class PoolReregisterTest(unittest.TestCase):
    def test_pool_reregisters_with_only_its_label(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            d = Path(tmpdir) / "app-gate-1"
            d.mkdir()
            (d / "config.sh").touch()
            with (
                mock.patch.object(apply, "RUNNER_BASE", Path(tmpdir)),
                mock.patch.object(apply, "mint_token", return_value="tok"),
                mock.patch.object(apply, "run", return_value=0) as run_cmd,
                mock.patch.object(apply, "_svc_restart", return_value=True),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                apply.reregister(
                    "o/app",
                    "app-gate-1",
                    "host-a",
                    extra_labels=("bigmem",),
                    pool="gate",
                )
            argv = run_cmd.call_args[0][0]
        self.assertIn("--no-default-labels", argv)
        self.assertEqual(argv[argv.index("--labels") + 1], "gate")
        self.assertEqual(argv[argv.index("--name") + 1], "host-a-app-gate-1")


class RepoSettingsTest(unittest.TestCase):
    """A repo's own labels and .env keys (runners.toml `[repos."o/r"]`) reach
    that repo's main runners on every path: install, re-register, and the .env
    convergence of runners already installed. `{dir}` is the runner's own dir."""

    def test_repo_env_is_converged_with_dir_expanded(self):
        updates = apply.runner_env_updates(
            "app-1",
            2,
            None,
            gated=False,
            repo_env={"AZURE_CONFIG_DIR": "{dir}/_tmp/azure"},
        )
        self.assertEqual(
            updates["AZURE_CONFIG_DIR"],
            str(apply.RUNNER_BASE / "app-1") + "/_tmp/azure",
        )

    def test_repo_env_never_reaches_a_pool_runner(self):
        updates = apply.runner_env_updates(
            "app-gate-1", 2, None, gated=False, pool=True, repo_env={"A": "b"}
        )
        self.assertNotIn("A", updates)

    def test_install_exports_repo_env_for_the_installer(self):
        with (
            mock.patch.object(apply.subprocess, "call", return_value=0) as call,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            apply.install_runners(
                "o/app", 1, 4, None, repo_env={"A": "{dir}/a", "B": "b"}
            )
        self.assertEqual(
            call.call_args.kwargs["env"]["EXTRA_ENV"], "SSH_AUTH_SOCK=\nA={dir}/a\nB=b"
        )

    def test_install_never_inherits_extra_env(self):
        with (
            mock.patch.dict(apply.os.environ, {"EXTRA_ENV": "STALE=1"}),
            mock.patch.object(apply.subprocess, "call", return_value=0) as call,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            apply.install_runners("o/app", 1, 4, None)
        self.assertNotIn("STALE", call.call_args.kwargs["env"]["EXTRA_ENV"])

    def test_pool_install_gets_no_repo_env(self):
        with (
            mock.patch.object(apply.subprocess, "call", return_value=0) as call,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            apply.install_runners("o/app", 1, 4, None, pool="gate", repo_env={"A": "b"})
        self.assertEqual(call.call_args.kwargs["env"]["EXTRA_ENV"], "SSH_AUTH_SOCK=")

    def test_runner_labels_are_the_hosts_then_the_repos(self):
        self.assertEqual(
            apply.runner_labels(("bigmem",), ("fly", "bigmem")), ("bigmem", "fly")
        )


class SshAgentHiddenTest(unittest.TestCase):
    """Jobs never get the host user's SSH agent unless their repo opts in: every
    runner's .env carries `SSH_AUTH_SOCK=`, which the runner reads as "unset this
    variable for jobs". A repo opts in by setting SSH_AUTH_SOCK in its env."""

    def test_a_repo_with_no_env_hides_the_agent(self):
        updates = apply.runner_env_updates("app-1", 2, None, gated=False)
        self.assertEqual(updates["SSH_AUTH_SOCK"], "")
        text = apply.upsert_env("TMPDIR=x\n", updates)
        self.assertIn("\nSSH_AUTH_SOCK=\n", text)

    def test_a_pool_runner_hides_the_agent(self):
        updates = apply.runner_env_updates(
            "app-gate-1", 2, None, gated=False, pool=True, repo_env={"A": "b"}
        )
        self.assertEqual(updates["SSH_AUTH_SOCK"], "")

    def test_an_opted_in_repo_gets_its_socket(self):
        updates = apply.runner_env_updates(
            "app-1",
            2,
            None,
            gated=False,
            repo_env={"SSH_AUTH_SOCK": "/run/agent.sock"},
        )
        self.assertEqual(updates["SSH_AUTH_SOCK"], "/run/agent.sock")
        text = apply.upsert_env("SSH_AUTH_SOCK=\n", updates)
        self.assertIn("SSH_AUTH_SOCK=/run/agent.sock\n", text)
        self.assertNotIn("SSH_AUTH_SOCK=\n", text)

    def test_a_repos_own_empty_value_is_one_line(self):
        updates = apply.runner_env_updates(
            "app-1", 2, None, gated=False, repo_env={"SSH_AUTH_SOCK": ""}
        )
        text = apply.upsert_env("TMPDIR=x\n", updates)
        self.assertEqual(text.count("SSH_AUTH_SOCK="), 1)
        # A runner that already hides it is left alone (no restart).
        self.assertIsNone(
            apply.upsert_env(text, updates),
        )

    def test_install_hides_the_agent_from_a_new_runners_first_job(self):
        with (
            mock.patch.object(apply.subprocess, "call", return_value=0) as call,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            apply.install_runners("o/app", 1, 4, None)
        self.assertEqual(call.call_args.kwargs["env"]["EXTRA_ENV"], "SSH_AUTH_SOCK=")

    def test_install_of_an_opted_in_repo_writes_its_socket_once(self):
        with (
            mock.patch.object(apply.subprocess, "call", return_value=0) as call,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            apply.install_runners(
                "o/app", 1, 4, None, repo_env={"SSH_AUTH_SOCK": "/run/agent.sock"}
            )
        self.assertEqual(
            call.call_args.kwargs["env"]["EXTRA_ENV"], "SSH_AUTH_SOCK=/run/agent.sock"
        )


class PoolEnvUpdatesTest(unittest.TestCase):
    """A pool job is light and never needs containers, so its runner opts out of
    the job-started OrbStack check through the hook's CONTAINER_RUNTIME override."""

    def test_pool_runner_opts_out_of_the_container_runtime(self):
        updates = apply.runner_env_updates(
            "app-gate-1", ci_slots=2, e2e_workers=None, gated=False, pool=True
        )
        self.assertEqual(updates["CONTAINER_RUNTIME"], "none")
        self.assertNotIn("CI_SLOTS", updates)

    def test_main_runner_leaves_the_container_runtime_to_the_config(self):
        updates = apply.runner_env_updates("app-1", 2, None, gated=True)
        self.assertNotIn("CONTAINER_RUNTIME", updates)
