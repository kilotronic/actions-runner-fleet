#!/usr/bin/env bash
# The GitHub Actions runner release both installers download. Shared by
# install.sh and install-linux.sh, so the two cannot drift apart.
#
# Renovate keeps it current: a custom manager in renovate.json watches the
# actions/runner GitHub releases and proposes each new one here; minor and
# patch bumps merge by themselves once CI is green. CI does not download the
# new release: the installers check each download against the SHA-256 in that
# release's notes, so a release without them fails at install. Without a bump,
# new runners come up on an old release, self-update before their first job,
# and are eventually refused registration by GitHub.
#
# Usage: . "$SCRIPT_DIR/_runner_version.sh"

# shellcheck disable=SC2034 # used by the installers that source this file
RUNNER_VERSION="2.339.1"
