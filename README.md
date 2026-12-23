# actions-runner-fleet

A kit of related tools for running **persistent** GitHub Actions self-hosted
runners on mixed Mac and Linux workstations — machines that sleep, share a
desktop, and already have Docker or OrbStack.

This is not Actions Runner Controller, and it is not an ephemeral VM scaler.
It converges a host's local runner set to a TOML inventory, with idle-guarded
scale-down, load shedding, and (optionally) OrbStack recovery across sleep.

## Config

Inventory lives **outside** this repo:

```text
$ACTIONS_RUNNER_CONFIG
$XDG_CONFIG_HOME/actions-runner/runners.toml
~/.config/actions-runner/runners.toml
```

See [`runners.toml.example`](runners.toml.example). Override per command with
`./apply.py --config PATH` or `APPLY_HOST=<name>`.

```toml
[fleet]
slot_gated_repos = ["app"]   # cap these repos' runner count at ci_slots

[hosts.ci-mac]
ci_slots = 2
container_runtime = "orbstack"  # opt-in host-lifetime OrbStack ensure
"acme/app" = 2
```

### Label-only pools

A host can also run, per repo, runners that take only jobs asking for one
label. They suit light, long-waiting jobs (an admission gate that polls until
its run may proceed) that must neither pick up ordinary `self-hosted` jobs nor
hold one of the host's CI slots:

```toml
[hosts.ci-mac]
labels = ["bigmem"]
"acme/app" = 2

[hosts.ci-mac.pools."acme/app"]
gate = 1        # label = runner count
```

A job with `runs-on: gate` lands only on these runners; `runs-on: self-hosted`
never does. Each registers with `--no-default-labels` and its pool label alone
(no `self-hosted`, OS or architecture labels, and none of the host's `labels`),
lives in `~/actions-runner/app-gate-<n>` as `<host>-app-gate-<n>`, and converges
like the repo's main runners (idle-guarded removal, the removal cap,
`.no-auto-prune`), with these differences:

- `ci_slots` and `fleet.slot_gated_repos` never cap a pool, and its runners get
  no `CI_SLOTS` or `E2E_WORKERS_OVERRIDE` in their `.env`.
- Their `.env` sets `CONTAINER_RUNTIME=none`, so a pool job skips the
  job-started OrbStack check, and a busy pool runner never keeps the OrbStack
  watchdog from recovering a wedged runtime.
- The load watchdog never pauses them for load, only for a
  [hold](#taking-a-host-off-new-jobs). The lid watchdog still does: a laptop
  that is shut or on battery is no place for a job of any size.

A label starts with a letter, must not be a runner default label
(`self-hosted`, `linux`, `x64`, ...) or appear in any host's or repo's `labels`, and its
`<repo>-<label>` must not be another repo's name on the host. Drop a pool (or
set it to `0`) to drain it. Add the `pools` key only once every host listing
it runs a kit that knows it: an older `apply.py` rejects the whole host entry
and stops converging that host until its checkout updates.

### A repo's own labels and `.env`

A repo can give its main runners, on every host that runs them, extra labels
and extra `.env` keys, for jobs that need something only that repo asks for
(another runner pool's label, its own sign-in folders):

```toml
[repos."acme/app"]
labels = ["fly"]
env = { AZURE_CONFIG_DIR = "{dir}/_tmp/azure", DOCKER_CONFIG = "{dir}/_tmp/docker" }
```

`{dir}` is the runner's own directory. A folder under `{dir}/_tmp` is emptied
after every job by the job-completed hook, so a sign-in kept there lasts one
job. The labels are added to the host's `labels`, at install, re-register and
on runners already registered; the keys are written at install and converged
into installed runners' `.env` (restarting idle ones), as `TMPDIR` is. Label-only
pools get neither. A pool's label may not be one of a repo's labels. Keys the
kit writes itself or its hooks rely on (`TMPDIR`, `CI_SLOTS`, `HOME`, `PATH`,
`ACTIONS_RUNNER_*`, ...) are refused. Removing a label leaves it on runners
already registered, as with host labels; remove it there by hand.
Removing a key from `env` leaves it in installed runners' `.env`; delete it
there by hand (except `SSH_AUTH_SOCK`, which goes back to empty, below). A kit
too old to know `repos` ignores the table.

### Jobs are not given the host's SSH agent

Runners run as the host's own user, so a job would otherwise be handed that
user's SSH agent and every key in it. Every runner's `.env`, label-only pools
included, gets `SSH_AUTH_SOCK=`; the runner unsets a variable with an empty
`.env` value for its jobs. This removes only the variable: a job runs as the
same user and can still find the socket if it goes looking (`launchctl getenv`,
`$XDG_RUNTIME_DIR`), so it keeps ordinary tools and actions off the agent and
is no wall against a hostile job. A repo whose jobs need an agent opts its main
runners back in (its pools keep it hidden) by naming the socket in its `env`:

```toml
[repos."acme/app"]
env = { SSH_AUTH_SOCK = "/run/user/1000/ssh-agent.sock" }
```

The value is written as it is (no `~` or `$VAR`), so it must be a path that
stays the same across logins and reboots; macOS's own agent socket under
`/private/tmp/com.apple.launchd.*` changes at every login and is no use here.
`SSH_AUTH_SOCK = ""` in a repo's `env` is the same as the default.
Existing runners get the line on the next maintenance update, which restarts
each idle runner; a busy one keeps its old environment until a later update
finds it idle.

`ollama_serve = true` on a host publishes that box's local ollama
(127.0.0.1:11434) to the tailnet via `tailscale serve`. Dropping the key tears
the forwarder down. ollama's API is unauthenticated; restrict who can connect
with a tailnet ACL.

### Job sounds

A host can chime when a job starts and ends. Put the files in a `sounds/`
directory next to `runners.toml`:

```text
~/.config/actions-runner/sounds/job-start.aiff   # played when a job starts
~/.config/actions-runner/sounds/job-end.aiff     # played when a job ends
```

The same `sounds/` directory is found under `$XDG_CONFIG_HOME/actions-runner/`,
or beside `$ACTIONS_RUNNER_CONFIG`, following the inventory lookup above.
**Nothing plays by default**, and this repo ships no sounds: an absent file is
silence, and each event is independent. Keep the files with your inventory.

Players are `afplay` on macOS, and `pw-play`, `paplay` or `ffplay` on Linux, in
that order. `aplay` is never used — it cannot decode AIFF and plays files it
does not recognise as raw noise. On Linux the runner's systemd `--user` service
needs a reachable PipeWire or PulseAudio session (a lingering user with
`XDG_RUNTIME_DIR` set); without one the player fails quietly and the job is
unaffected.

The player is launched outside the runner's orphan-process cleanup. Without
that, a sound started from the job-completed hook is killed within milliseconds,
before it plays.

## Tools

| Tool                              | What it does                                                                                                          |
| --------------------------------- | --------------------------------------------------------------------------------------------------------------------- |
| `apply.py`                        | Converge local runners to the TOML (add / re-register / idle-guarded remove), then restart hung listeners             |
| `load-watchdog.py`                | Pause idle listeners when per-core load is high; resume when it drops. `--hold` keeps the host off new jobs           |
| `lid-watchdog.py`                 | Pause idle listeners on a laptop whose lid is closed, or that has been on battery for 30 min (macOS; no-op elsewhere) |
| `maintenance-timer.py`            | Every 2h and after each job: `update-host.sh`, so hosts self-heal                                                     |
| `runner_timers.py`                | Shared launchd / systemd `--user` installer                                                                           |
| `orbstack-watchdog.py`            | Installed only when `container_runtime = "orbstack"`                                                                  |
| `ollama_serve.py`                 | Opt-in: publish local ollama to the tailnet; tear down when the flag is off                                           |
| `hooks/ensure-orbstack.sh`        | Four-state OrbStack recovery (healthy / down / slow / wedged)                                                         |
| `install.sh` / `install-linux.sh` | Register runners, install load / lid / maintenance timers                                                             |
| `status.sh`                       | Report runners, free space, how long small writes take, container runtime and (if present) a CI database container    |
| `runner-status.30s.py`            | SwiftBar menu bar plugin showing live fleet status (macOS)                                                            |
| `install-menubar.sh`              | Install the SwiftBar plugin above                                                                                     |
| `install-polkit-rule.sh`          | Opt-in: let the runner user hold logind sleep inhibitors (Linux)                                                      |
| `exclude-ci-paths.sh`             | Keep Time Machine / Backblaze / Photos off the CI work trees; report the rest (macOS)                                 |
| `exclude-spotlight.sh`            | Report what Spotlight still indexes under the CI trees; the exclusion itself is GUI-only (macOS)                      |
| `reclaim-ci-disk.sh`              | Thin Time Machine local snapshots when a CI host runs low on disk (macOS)                                             |
| `prune.sh`                        | Reclaim runner disk: stale `_diag` logs and idle `_work/_temp` (dry-run by default)                                   |
| `docker_cache.py`                 | Keep the Docker build cache under 40 GiB (`CI_DOCKER_CACHE_MAX_GIB`); skipped while busy, up to a day                 |
| `runner_versions.py`              | Remove runner versions no runner uses: old cached tarballs, shared externals, self-update leftovers                   |

OrbStack ensure is a **host** concern: the job-started hook runs before GitHub
sets up `jobs.<name>.container`, and the watchdog runs when no job is queued.
It is not a GitHub Action.

In-job services (Postgres, admission semaphores) belong in the workflow, not
here.

## Quick start

**Before you start**, you need `git` (to clone this repo), Python 3.11+, and the
GitHub CLI `gh` — installed and authenticated before the installer runs, since
it registers runners through `gh`.

- **macOS:** Homebrew, then `brew install gh`. The installer brew-installs
  Python and zstd if they are missing.
- **Debian/Ubuntu:** a fresh machine has neither `git` nor `gh`, so start with
  `sudo apt-get install -y git gh`. The installer installs Docker, Python and
  everything else it needs.

Runners install on macOS (Apple silicon or Intel) and on Linux (x64 or arm64);
the installer picks the matching runner build. The runner releases no longer
ship a 32-bit ARM build, so the installer refuses an armv7l machine.

1. Copy `runners.toml.example` to `~/.config/actions-runner/runners.toml` and
   edit host keys (`hostname -s`) and `owner/repo` counts.
2. `gh auth login` (on macOS over SSH, store the token in `hosts.yml`, not the
   login keychain — see [`docs/gh-auth-over-ssh.md`](docs/gh-auth-over-ssh.md)).
3. `./install.sh owner/repo` or `./install-linux.sh owner/repo`
4. `./apply.py --dry-run` then `./apply.py`

Disable auto-update with `touch ~/actions-runner/.no-auto-update`. Disable
destructive removals with `touch ~/actions-runner/.no-auto-prune`. Disable the
hung-listener sweep with `touch ~/actions-runner/.no-runner-health`.

Keep each host's checkout on `main`. `update-host.sh` only fast-forwards the
branch the checkout is on, and it exits quietly, skipping convergence too, when
that branch has no upstream or cannot fast-forward. A host left on a merged
feature branch stops updating without an error.

What a workflow has to do itself on hosts like these (browser tests, ports, time limits, canceled runs):
[`docs/jobs-on-shared-hosts.md`](docs/jobs-on-shared-hosts.md).

## Taking a host off new jobs

Before you work on a host (an update that needs a reboot, a disk to clear), hold it:

```sh
./load-watchdog.py --hold 60    # no new job for up to 60 minutes; returns once no runner is online
./load-watchdog.py --release    # take jobs again now
```

A job under way finishes; each runner then goes offline, still registered, and GitHub sends its next job
elsewhere or queues it. Waiting for a host to be free by itself does not work while jobs queue: a runner gets its next
job within seconds of the last. The command looks every second, so a runner can still take one more job in that
moment; it then waits for that one too. Its one gap is the load watchdog's own: a job GitHub hands over at the very
moment a runner is stopped, before anything of it runs, can be lost and need a re-run.

A hold always ends by itself, so a crash or a forgotten hold never leaves the host out of use: within a minute of its
end the load watchdog's timer brings the runners back (main runners once load is low). Maintenance (`update-host.sh`)
does nothing while a hold lasts. After a reboot the runners start again and can take jobs until the timer's first tick,
about a minute later; run `--hold` again to know when the host is free. `./load-watchdog.py --status` shows it. A host with `.no-load-watchdog` cannot be held.

## Removing runners

To retire a repo's runners on a host, set its count to `0` in `runners.toml` (or
delete the entry). The next update removes them, idle runners only.

`./uninstall.sh owner/repo` (or `./uninstall-linux.sh owner/repo`) removes a
repo's runners immediately, but it does not edit the inventory: while the repo is
still listed for the host, the maintenance timer reinstalls it on its next update.
The uninstaller warns when that is about to happen.

When the last runner on a host is removed, the uninstaller also removes the
host's timers and the kit's files under `~/actions-runner` — hooks, caches and
state. Logs are kept, and the inventory in `~/.config/actions-runner` (including
any job sounds) is never touched.

## Laptops: lid and battery (macOS)

A laptop runner keeps receiving jobs when it should not. With the lid closed,
Power Nap keeps the listener's long-poll alive, so GitHub still assigns it
work. Unplugged, it can sleep mid-job: each listener runs under
`caffeinate -s` (the launchd plist), which holds system sleep off only on
AC power. Either way the job ends `cancelled` or
`failure`, with a step that never finished.

`lid-watchdog.py` stops a laptop's **idle** listeners, so they go offline and
GitHub routes work elsewhere, when either

- the lid is closed, or
- the host has been on battery for more than 30 minutes
  (`BATTERY_GRACE_SECONDS`), as `pmset -g batt` reports it.

It brings them back once neither holds — lid open, on AC power — except any
the load watchdog still has offline. The load watchdog, in turn, leaves its
own paused runners offline while either condition holds. Neither resumes any
during a [hold](#taking-a-host-off-new-jobs). A job that is
already running is never interrupted. Desktops and minis (no lid, no internal
battery) and Linux hosts are untouched.

```sh
./lid-watchdog.py --status          # lid, power, battery clock, and what a tick would do
./lid-watchdog.py --tick --dry-run  # evaluate once, change nothing
```

Opt out per host with `touch ~/actions-runner/.no-power-watchdog` (the
battery condition only), or `touch ~/actions-runner/.no-lid-watchdog` (the
whole watchdog, battery condition included).

The battery clock is wall time, saved in `~/actions-runner/lid-watchdog.state`.
The watchdog runs every 15s on a launchd timer, which cannot fire while the Mac
sleeps; time asleep still counts toward the 30 minutes, so the first tick after
a wake acts at once. What it cannot do:

- **Act before that first tick.** A listener still online when the Mac went to
  sleep can take a job on a Power Nap wake before the watchdog runs.
- **See an unplug that happened during sleep.** The clock starts at the first
  tick that reads battery, so it runs from the wake, not from the unplug.
- **Rescue a job already running** when either condition begins.

The first gap closes only if a sleeping laptop stops long-polling. Turning off
Power Nap on battery does that; the installer leaves the setting alone:

```sh
sudo pmset -b powernap 0   # check with: pmset -g custom
```

## Sleep inhibitors (Linux)

On Linux the job hooks hold a logind sleep inhibitor while a job runs, and for 15
minutes after it, so an idle-suspend policy cannot suspend the machine mid-job
or between jobs. If a job log shows

```text
warning: sleep inhibitor was refused; this box may suspend mid-job
warning: post-job sleep inhibitor was refused; this box may suspend between jobs
```

the runner user is not allowed to take one. polkit's default policy grants sleep
inhibitors only to processes in an active login session, and the runner service
runs outside any session — so it is refused whenever the runner user has no
active session, as on a headless machine nobody is logged in to. On a machine
that never suspends, the warning is harmless.

`install-linux.sh` offers to install this at the end of a fresh install, which
is the moment someone is actually at a shell on the host. If you skipped it then,
or the host predates that, run it yourself — once per host, **as the runner
user**, not under sudo (the rule names whoever runs it):

```sh
./install-polkit-rule.sh              # for the current user
./install-polkit-rule.sh --dry-run    # print the exact rule first, change nothing
./install-polkit-rule.sh --user ci    # for a different runner user
./install-polkit-rule.sh --uninstall  # remove it
```

It renders `polkit/49-actions-runner-inhibit.rules.in` for that user and installs
it to `/etc/polkit-1/rules.d/`. polkit reads `rules.d` immediately, so the next
job's hooks hold their inhibitors. The rule grants **only** `inhibit-block-sleep`
and `inhibit-block-idle`, and only to that one user.

Installing is a deliberate, explicit act: it is a privileged policy change, and a
machine that never suspends does not need it. So no installer runs it for you,
and `update-host.sh` will never create the rule — it only keeps an
already-installed one in sync with the template, so editing the template and
letting convergence carry it is the supported way to change it.

`--dry-run` works anywhere, including macOS, so you can read the exact rule
before granting anything. If polkit itself is missing the script says so
(Debian/Ubuntu: `sudo apt-get install -y polkitd`).

**Checking it over SSH is misleading** — SSH opens a login session, so the
inhibitor is granted while you look. Read a job log for
`sleep inhibitor was refused` instead.

## Hung listeners

Every restart mechanism here keys off process _exit_: the launchd plist's
`KeepAlive`/`SuccessfulExit`, and the systemd unit's `Restart=`. A listener that
**hangs instead of exiting** therefore defeats all of them. This is not
hypothetical — a runner took a job, lost its worker, and sat with that job still
assigned for ten days: `run.sh` alive, PID present in `launchctl list`, and
`offline` on GitHub the whole time. Nothing noticed, and the host quietly ran at
half its configured capacity for a week and a half.

`apply.py` sweeps for exactly that mismatch after converging each repo: a runner
**registered-but-offline on GitHub while its service is running locally and it
holds no `Runner.Worker`**. Four guards keep it from bouncing anything healthy —
a busy runner is working (an offline status against a live worker is a
GitHub-side blip); a runner the load or lid watchdog paused is offline on
purpose; a stopped service is somebody's deliberate act; and an _unregistered_
dir is `decide()`'s re-register case, not this one.

Detection is debounced on **elapsed time**, not on a count of passes: a runner
must still be hung `HUNG_GRACE_SECONDS` (2h, one maintenance tick) after it was
first flagged. A count would mean nothing here, because `apply.py` runs on every
job-completed hook as well as the timer — "seen twice in a row" can be two
passes seconds apart on a busy host. The suspect clock lives in
`~/actions-runner/runner-health.state`, is cleared the moment a runner comes
back online, and is dropped when a runner dir disappears (dir names get reused,
and an inherited timestamp would skip the grace window). A restarted runner is
dropped from the state too, bounding this to at most one restart per runner per
grace period: a runner that genuinely cannot be revived bounces every 2h and
says so in `update.log` rather than spinning in a relaunch loop.

Worst-case recovery is two grace periods (~4h) from the moment a listener
wedges. Listener log mtime was evaluated as a cheaper, network-free signal and
rejected: a listener rotates to a fresh `_diag/Runner_*.log` on every restart
(and `apply.py` restarts runners routinely), so a stale log tracks restarts
rather than health — and the wedged listener above still logged sporadically
across its ten days.

## Accepted risks

- **Hosts run whatever lands on `main`.** Every host fast-forwards to `main` on
  each maintenance tick (every 2 hours and after each job) and runs it with the
  runner's GitHub sign-in, Docker and network access. `main` requires a pull
  request and passing checks, with no bypass, but a merged change reaches every
  host with no person in between, including a merge by an agent. Accepted by
  Jason Luther on 2026-11-26 instead of hosts running only release tags he cuts
  by hand. Reopen if `main` gains a bypass, someone other than Jason and his
  agents can merge to it, or the hosts start holding production secrets.

## License

MIT — Kilotronic LLC
