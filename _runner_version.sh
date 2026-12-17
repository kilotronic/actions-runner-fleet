#!/usr/bin/env bash
# The GitHub Actions runner release both installers download. Shared by
# install.sh and install-linux.sh, so the two cannot drift apart.
#
# Renovate keeps it current: a custom manager in renovate.json watches the
# actions/runner GitHub releases and proposes each new one here; minor and
# patch bumps merge by themselves once CI is green. Without a bump, new runners
# come up on an old release, self-update before their first job, and are
# eventually refused registration by GitHub.
#
# The installers check each download against the SHA-256 in the release's
# notes, read by runner_notes and runner_sha below. CI runs the same functions
# (check-runner-release.sh) for every build _runner_arch.sh can pick, so a
# release the installers cannot verify fails the bump, not the next install.
#
# Usage: . "$SCRIPT_DIR/_runner_version.sh"

# shellcheck disable=SC2034 # used by the installers that source this file
RUNNER_VERSION="2.339.1"

# runner_tarball <build>: the release archive's file name for a build.
runner_tarball() { echo "actions-runner-$1-${RUNNER_VERSION}.tar.gz"; }

# runner_url <build>: where the release archive for a build downloads from.
runner_url() {
  echo "https://github.com/actions/runner/releases/download/v${RUNNER_VERSION}/$(runner_tarball "$1")"
}

# runner_notes: print the pinned release's notes (needs an authenticated gh).
runner_notes() {
  gh api "repos/actions/runner/releases/tags/v${RUNNER_VERSION}" --jq .body
}

# runner_sha <build>: read release notes on stdin and print the build's
# SHA-256, from between its <!-- BEGIN SHA <build> --> markers, or print
# nothing and return 1.
runner_sha() {
  local sha
  sha="$(sed -n "s/.*<!-- BEGIN SHA $1 -->\([a-f0-9]\{64\}\)<!-- END SHA.*/\1/p" | head -n 1)"
  [[ -n "$sha" ]] && echo "$sha"
}
