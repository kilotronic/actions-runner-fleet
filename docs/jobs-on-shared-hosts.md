# Writing jobs that run well on these hosts

A runner here is not a fresh machine. Several runners share one host's network, disk, Docker and desktop, and a job
finds what earlier jobs left. The kit empties `TMPDIR` after each job; the rest is up to the workflow. Each rule below
comes from failures that looked like something else.

## Browser tests

- **Give them their own network (Linux).** When another job on the host starts or stops a container, the host's
  network changes, and Chrome drops every request under way with `ERR_NETWORK_CHANGED`, requests to `localhost`
  included. Run the server and the browser together in a network of their own, where nothing else can change it:

  ```sh
  sudo -E unshare --net -- sh -c \
    'ip link set lo up && exec sudo -u "$1" -E env "PATH=$2" "TMPDIR=$3" npm test' \
    sh "$(id -un)" "$PATH" "$TMPDIR"
  ```

  Only `localhost` works in there, so install dependencies first. `sudo` drops `PATH` and `TMPDIR`
  even with `-E`, so the command passes them on. It needs passwordless `sudo`; without it, look for
  that error, and for a container started 1 to 3 seconds before, before blaming the page.

- **Start Chrome with `--password-store=basic` (Linux).** On a host with a desktop, Chrome asks the desktop's password
  store for a key and loads no page until it answers. A locked store never does, and the test hangs with no output.

## Ports and leftovers

- **Let the system pick ports.** Listen on port 0 and read back the number, for servers and for Chrome's
  `--remote-debugging-port`. A fixed port collides with a neighbor's job, or with a process an earlier job left.
- **Name containers and volumes after the run**, and remove them in a step with `if: always()`. A canceled job can skip
  its cleanup, so remove old ones at the start too, by the repo's own label, never every container on the host.

## Time limits

- **Limit each call that can hang, and say what hung.** A job that ends at its own limit says only that time ran
  out, not on what.
- **Set `timeout-minutes` well above the slowest host's normal time.** A limit taken from the fastest host ends healthy
  runs on the others. Look at how many tests had passed before calling such a run hung.

## Canceled runs

After a cancel, a job with `if: always()` still waits for a runner. While jobs queue it can wait long, and a newer run
in the same `concurrency` group waits behind it. (On a cleanup _step_, `always()` is right.)

- **A job no merge depends on** (a summary, an upload): use `if: ${{ !cancelled() }}`, which a cancel skips.
- **A job that is a required check keeps `always()`**, and fails unless every `needs.*.result` is `success`: GitHub
  counts a skipped required check as passed, so `!cancelled()` would let a canceled, untested commit merge. Run it on a
  GitHub-hosted runner or in a [label-only pool](../README.md#label-only-pools), where it does not wait behind the heavy
  jobs.
- A run already stuck that way ends with `gh api -X POST repos/<owner>/<repo>/actions/runs/<id>/force-cancel`.

## Slow jobs

- **Compare the same job on two hosts before changing the job.** `./status.sh <owner/repo>` shows how long small writes take; a slow
  answer there slows installs, databases and git, whatever the job does.
- **Measure the wait and the run apart.** A job's `created_at` to `started_at` is time spent waiting for a runner; more
  runners help only that part.
