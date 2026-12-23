#!/usr/bin/env bash
# Job-started hook: runs before each job on the self-hosted runner.
# Set via ACTIONS_RUNNER_HOOK_JOB_STARTED in the runner's .env file.
#
# Host concerns, none of which a workflow step can handle:
#
# 1. Run the paired sidecars before the job starts — environment sampling
#    and an optional chime (see hooks/_sidecars.sh).
# 2. Hold a sleep inhibitor for the lifetime of the job, so an idle-suspend
#    policy cannot suspend the box mid-job (see below).
# 3. If this host opts into OrbStack via runners.toml
#    (`container_runtime = "orbstack"`), recover a stopped or wedged daemon
#    before GitHub sets up jobs.<name>.container.
#
# It also prints the kit's commit in the job log.

HOOKS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BASE="$(cd "$HOOKS/.." && pwd)"
RT="${CONTAINER_RUNTIME:-}"

# Sampled BEFORE ensure-orbstack.sh below: the snapshot is meant to describe the
# state the job arrived into, not the state after this hook has perturbed it.
# ── This job's temp dir ──────────────────────────────────────────────────────
#
# apply.py points each runner's TMPDIR at its own `_tmp` (see
# runner_env_updates) and job-completed.sh empties it after the job. Create it
# here because that wipe, a fresh install, or a pruned disk can all leave the
# path missing, and a TMPDIR that does not exist breaks tools in ways that read
# as anything but a missing directory. Best-effort: never fail a job over it.
[[ -n "${TMPDIR:-}" ]] && mkdir -p "$TMPDIR" 2>/dev/null

# shellcheck source=hooks/_sidecars.sh
[[ -r "$HOOKS/_sidecars.sh" ]] && . "$HOOKS/_sidecars.sh" && run_sidecars started

TOOLS=""
[[ -f "$BASE/.repo-path" ]] && TOOLS="$(<"$BASE/.repo-path")"

# Which kit this job ran under. Hosts update one by one, so while a kit change
# spreads, comparing jobs before and after it needs this line in their logs.
KIT="$([[ -n "$TOOLS" ]] && git -C "$TOOLS" rev-parse --short HEAD 2>/dev/null || true)"
[[ -n "$KIT" ]] && echo "runner kit $KIT"

if [[ -z "$RT" && -n "$TOOLS" ]]; then
  if [[ -f "$TOOLS/fleet_config.py" ]]; then
    RT="$(python3 "$TOOLS/fleet_config.py" --container-runtime 2>/dev/null || true)"
  fi
fi

if [[ "$RT" == orbstack && -x "$HOOKS/ensure-orbstack.sh" ]]; then
  "$HOOKS/ensure-orbstack.sh" --full || true
fi

# ── Keep the box awake for the duration of this job ──────────────────────────
#
# A desktop-flavoured host suspends itself when idle, and a runner is not a
# session that counts as activity. Worse, the usual hardening is not enough on
# its own: `logind`'s IdleAction only governs logind's OWN idle timer, while a
# graphical login screen left sitting at the greeter runs its session daemon's
# power policy and calls Suspend() directly. A box can therefore have
# IdleAction=ignore and still suspend on a 15-minute greeter timeout.
#
# The failure that follows is expensive and hard to read: the worker freezes
# mid-job, the service retires the job while the host is unreachable, and the
# runner wakes hours later to complete a job that no longer exists — surfacing
# as an unauthorized/404 completion with no step output and no log to upload.
# It looks like a network or service fault, not a power one.
#
# A block:sleep inhibitor makes logind refuse those Suspend() calls outright.
# `tail --pid` ties the inhibitor's lifetime to the job worker rather than to
# this hook, which exits immediately; the runner reaps both as orphans when the
# job ends, so there is nothing to clean up on the happy path or after a crash.
#
# Best-effort by contract: a host without systemd, or a polkit policy that
# refuses the inhibitor, must not fail the job. The warning is on stderr so an
# unexpected denial is visible in the job log instead of silently no-op'ing —
# a silent no-op here is what let this go unnoticed through many jobs.
#
# macOS needs its own branch, and went without one until 2026-09-16. Gating the
# whole block on `systemd-inhibit` meant every Darwin host fell straight through
# it with nothing held — laptops included. The symptom is the one described
# above, and it is easy to misread: in a sample of 120 CI runs, eight jobs
# finished with EVERY step green and the job still marked failed, and on one
# host the job's completed_at preceded its own last step's by 2-4 minutes —
# the runner reporting into a job the service had already retired while the
# machine slept.
#
# `caffeinate -w` is the direct analogue of the `tail --pid` trick: it holds the
# assertion until that pid exits, so the inhibitor's lifetime is the worker's
# and the runner reaps it as an orphan exactly like the Linux pair. `-i` blocks
# idle sleep and `-s` blocks system sleep while on AC; display sleep is left
# alone on purpose, since keeping a laptop's panel lit all night is cost with no
# benefit. A closed lid still forces sleep regardless — that is lid-watchdog.py's
# problem, not this one.
if command -v systemd-inhibit >/dev/null 2>&1; then
  WORKER_PID="${PPID:-$$}"
  systemd-inhibit --what=sleep --mode=block \
    --who="actions-runner" --why="CI job in progress" \
    tail --pid="$WORKER_PID" -f /dev/null >/dev/null 2>&1 &
  INHIBIT_PID=$!
  # `cmd &` reports only that the fork happened, so it cannot tell us whether
  # the inhibitor was actually granted — a denied systemd-inhibit exits
  # immediately.
  # Poll, do not sample once: a refused inhibitor exits within milliseconds of
  # STARTING, and a single fixed sleep cannot tell "has not started yet" from
  # "is holding". Sampling once failed 4 of 12 runs of the job-completed sandbox
  # test, always in the dangerous direction — claiming an inhibitor that was
  # refused, which is the silent failure this block exists to prevent.
  for _ in 1 2 3 4 5; do
    sleep 0.1
    kill -0 "$INHIBIT_PID" 2>/dev/null || break
  done
  if kill -0 "$INHIBIT_PID" 2>/dev/null; then
    echo "systemd-inhibit PID $INHIBIT_PID — blocking idle-suspend for job worker $WORKER_PID"
  else
    echo "warning: sleep inhibitor was refused; this box may suspend mid-job" >&2
  fi
elif command -v caffeinate >/dev/null 2>&1; then
  WORKER_PID="${PPID:-$$}"
  caffeinate -i -s -w "$WORKER_PID" >/dev/null 2>&1 &
  INHIBIT_PID=$!
  # Same check, and the same polling, as the systemd branch above: caffeinate
  # exits immediately if $WORKER_PID is already gone or unwaitable.
  for _ in 1 2 3 4 5; do
    sleep 0.1
    kill -0 "$INHIBIT_PID" 2>/dev/null || break
  done
  if kill -0 "$INHIBIT_PID" 2>/dev/null; then
    echo "caffeinate PID $INHIBIT_PID — blocking idle-sleep for job worker $WORKER_PID"
  else
    echo "warning: sleep inhibitor was refused; this box may suspend mid-job" >&2
  fi
fi

exit 0
