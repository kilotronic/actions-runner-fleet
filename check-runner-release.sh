#!/usr/bin/env bash
# Check that the pinned GitHub Actions runner release (_runner_version.sh) has
# what the installers need: the release exists, and its notes carry a SHA-256
# for every build _runner_arch.sh can pick. With --download <build>, also
# download that build's archive and match it against its checksum.
#
# Renovate's runner bumps merge once CI is green; this is the CI step that
# looks at the release, so one the installers cannot verify fails the bump,
# not every new install. It reads the notes with the installers' own
# functions (runner_notes, runner_sha, runner_url), so it checks what they run.
#
# Needs an authenticated gh (in CI, GH_TOKEN set to the workflow's token).
#
# Usage: ./check-runner-release.sh [--download <build>]

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=_runner_version.sh
. "$SCRIPT_DIR/_runner_version.sh"
# shellcheck source=_runner_arch.sh
. "$SCRIPT_DIR/_runner_arch.sh"

die() {
  echo "error: $*" >&2
  exit 1
}

DOWNLOAD=""
case "${1:-}" in
  "") ;;
  --download)
    DOWNLOAD="${2:-}"
    [[ -n "$DOWNLOAD" ]] || die "--download needs a build, one of: ${RUNNER_BUILDS[*]}"
    [[ " ${RUNNER_BUILDS[*]} " == *" $DOWNLOAD "* ]] \
      || die "the installers never download $DOWNLOAD; pick one of: ${RUNNER_BUILDS[*]}"
    ;;
  *) die "usage: $0 [--download <build>]" ;;
esac

NOTES="$(runner_notes)" || die "could not read the notes of runner release v${RUNNER_VERSION}"

status=0
for build in "${RUNNER_BUILDS[@]}"; do
  if sha="$(runner_sha "$build" <<<"$NOTES")"; then
    echo "ok: v${RUNNER_VERSION} $build $sha"
  else
    echo "error: release v${RUNNER_VERSION} notes have no SHA-256 for $build" \
      "(<!-- BEGIN SHA $build -->); the installers would stop at" \
      "\"Could not extract checksum from release notes\"" >&2
    status=1
  fi
done
((status == 0)) || exit 1

if [[ -n "$DOWNLOAD" ]]; then
  expected="$(runner_sha "$DOWNLOAD" <<<"$NOTES")"
  dir="$(mktemp -d)"
  trap 'rm -rf "$dir"' EXIT
  archive="$dir/$(runner_tarball "$DOWNLOAD")"
  curl -fsSL --retry 3 -o "$archive" "$(runner_url "$DOWNLOAD")" \
    || die "could not download $(runner_url "$DOWNLOAD")"
  if command -v sha256sum >/dev/null; then
    actual="$(sha256sum "$archive" | awk '{print $1}')"
  else
    actual="$(shasum -a 256 "$archive" | awk '{print $1}')"
  fi
  [[ "$actual" == "$expected" ]] \
    || die "checksum mismatch for $(runner_tarball "$DOWNLOAD"): notes say $expected, download is $actual"
  echo "ok: downloaded $(runner_tarball "$DOWNLOAD") matches its checksum"
fi
