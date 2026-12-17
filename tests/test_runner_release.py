"""Tests for check-runner-release.sh: CI's check that the pinned runner release
has what the installers need.

Renovate moves RUNNER_VERSION in _runner_version.sh and the bump merges itself
once CI is green, but CI never looked at the release. The installers check each
download against the SHA-256 in the release's notes, between
`<!-- BEGIN SHA <build> -->` markers, so a release without them (or without a
build the installers pick) would merge green and then fail every new install at
"Could not extract checksum from release notes". The check reads the notes with
the installers' own functions from _runner_version.sh, for every build
_runner_arch.sh can pick, and can download one archive to match its checksum.

These tests run it against a stub `gh` and `curl`, so they need no network.
"""

import hashlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
CHECK = REPO / "check-runner-release.sh"
VERSION = REPO / "_runner_version.sh"
ARCH = REPO / "_runner_arch.sh"
BASH = shutil.which("bash")
INSTALLERS = ["install-linux.sh", "install.sh"]


def _bash(script: str) -> str:
    return subprocess.run(
        [BASH, "-c", script],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    ).stdout.strip()


def pinned_version() -> str:
    return _bash(f'. "{VERSION}" && echo "$RUNNER_VERSION"')


def runner_builds() -> list[str]:
    return _bash(f'. "{ARCH}" && echo "${{RUNNER_BUILDS[@]}}"').split()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


ARCHIVE = b"a runner archive\n"


def notes(shas: dict[str, str]) -> str:
    """Release notes in the format actions/runner uses (copied from v2.339.1's)."""
    v = pinned_version()
    lines = [
        "## SHA-256 Checksums",
        "The SHA-256 checksums for the packages included in this build are shown below:",
    ]
    for build, sha in shas.items():
        lines.append(
            f"- actions-runner-{build}-{v}.tar.gz "
            f"<!-- BEGIN SHA {build} -->{sha}<!-- END SHA {build} -->"
        )
    return "\r\n".join(lines) + "\r\n"


def all_builds(sha: str = _sha(ARCHIVE)) -> dict[str, str]:
    return {b: sha for b in runner_builds()}


def _stub(path: Path, body: str) -> None:
    path.write_text(f"#!{BASH}\n{body}\n")
    path.chmod(0o755)


def run_check(tmp_path, release_notes, *args, gh_fails=False, archive=ARCHIVE):
    """Run the check with a stub gh that serves `release_notes` for the pinned
    tag only, and a stub curl that writes `archive` to its -o file."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (tmp_path / "notes").write_text(release_notes)
    (tmp_path / "archive").write_bytes(archive)
    tag = f"v{pinned_version()}"
    _stub(
        bindir / "gh",
        f"""[ "{int(gh_fails)}" = 1 ] && {{ echo 'HTTP 404: Not Found' >&2; exit 1; }}
[ "$1 $2 $3 $4" = "api repos/actions/runner/releases/tags/{tag} --jq .body" ] || {{ echo "stub gh: unexpected $*" >&2; exit 2; }}
cat "{tmp_path / "notes"}\"""",
    )
    _stub(
        bindir / "curl",
        f"""out=
while [ $# -gt 0 ]; do [ "$1" = -o ] && out=$2; shift; done
cp "{tmp_path / "archive"}" "$out\"""",
    )
    return subprocess.run(
        [BASH, str(CHECK), *args],
        env={"PATH": f"{bindir}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )


def test_the_builds_the_installers_can_pick_are_the_ones_releases_ship():
    # v2.339.1 ships no linux-arm build; an armv7l machine must be refused
    # before the download, not sent to a 404.
    assert sorted(runner_builds()) == [
        "linux-arm64",
        "linux-x64",
        "osx-arm64",
        "osx-x64",
    ]


def test_a_release_with_every_checksum_passes(tmp_path):
    r = run_check(tmp_path, notes(all_builds()))
    assert r.returncode == 0, r.stderr
    for b in runner_builds():
        assert b in r.stdout


def test_notes_without_the_markers_fail(tmp_path):
    """The planted defect from the issue: the notes stop carrying the markers."""
    plain = notes(all_builds()).replace("<!-- BEGIN SHA", "<!-- SHA")
    r = run_check(tmp_path, plain)
    assert r.returncode != 0
    for b in runner_builds():
        assert f"no SHA-256 for {b}" in r.stderr


def test_notes_missing_one_build_fail_naming_it(tmp_path):
    shas = all_builds()
    del shas["osx-x64"]
    r = run_check(tmp_path, notes(shas))
    assert r.returncode != 0
    assert "no SHA-256 for osx-x64" in r.stderr
    assert "no SHA-256 for osx-arm64" not in r.stderr


def test_a_truncated_checksum_is_not_a_checksum(tmp_path):
    r = run_check(tmp_path, notes(all_builds(_sha(ARCHIVE)[:40])))
    assert r.returncode != 0


def test_a_missing_release_fails(tmp_path):
    r = run_check(tmp_path, "", gh_fails=True)
    assert r.returncode != 0
    assert f"v{pinned_version()}" in r.stderr


def test_a_downloaded_archive_matching_its_checksum_passes(tmp_path):
    r = run_check(tmp_path, notes(all_builds()), "--download", "linux-arm64")
    assert r.returncode == 0, r.stderr


def test_a_downloaded_archive_not_matching_its_checksum_fails(tmp_path):
    r = run_check(
        tmp_path, notes(all_builds()), "--download", "linux-arm64", archive=b"other"
    )
    assert r.returncode != 0
    assert "mismatch" in r.stderr


def test_downloading_a_build_the_installers_never_pick_is_refused(tmp_path):
    r = run_check(tmp_path, notes(all_builds()), "--download", "win-x64")
    assert r.returncode != 0


@pytest.mark.parametrize("installer", INSTALLERS)
def test_installers_read_the_checksum_with_the_shared_functions(installer):
    """One parser: the check proves only what the installers really run."""
    text = (REPO / installer).read_text()
    assert "BEGIN SHA" not in text, f"{installer} parses the notes itself"
    assert "releases/tags" not in text, f"{installer} fetches the notes itself"
    assert 'RELEASE_NOTES="$(runner_notes)"' in text
    assert 'runner_sha "$RUNNER_ARCH" <<<"$RELEASE_NOTES"' in text
    assert 'RUNNER_URL="$(runner_url "$RUNNER_ARCH")"' in text


def test_ci_runs_the_check_with_a_download():
    ci = (REPO / ".github/workflows/ci.yml").read_text()
    assert "./check-runner-release.sh --download" in ci
