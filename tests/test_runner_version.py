"""Tests for _runner_version.sh: the one place the runner version is pinned.

Both installers used to pin RUNNER_VERSION on their own line, and nothing moved
either pin: new runners came up on an old release and had to self-update before
their first job, and GitHub stops registering runners that fall too far behind.
The version now lives in one file that both installers source, and a Renovate
custom manager in renovate.json proposes each new actions/runner release there.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
HELPER = REPO / "_runner_version.sh"
INSTALLERS = ["install-linux.sh", "install.sh"]
BASH = shutil.which("bash")


def pinned_version() -> str:
    """The version _runner_version.sh sets, as bash reads it."""
    r = subprocess.run(
        [BASH, "-c", f'. "{HELPER}" && echo "$RUNNER_VERSION"'],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    return r.stdout.strip()


def _js_to_py(pattern: str) -> str:
    """Renovate's patterns are JavaScript regexes: named groups are (?<n>...)."""
    return pattern.replace("(?<", "(?P<")


def _runner_manager() -> dict:
    managers = json.loads((REPO / "renovate.json").read_text()).get(
        "customManagers", []
    )
    found = [m for m in managers if m.get("depNameTemplate") == "actions/runner"]
    assert len(found) == 1, "renovate.json needs one custom manager for actions/runner"
    return found[0]


def test_pinned_version_is_a_release_number():
    assert re.fullmatch(r"\d+\.\d+\.\d+", pinned_version())


@pytest.mark.parametrize("installer", INSTALLERS)
def test_installer_sources_the_pin_and_sets_no_version_of_its_own(installer):
    text = (REPO / installer).read_text()
    assert re.search(r'^\. "\$SCRIPT_DIR/_runner_version\.sh"$', text, re.MULTILINE), (
        f"{installer} must source _runner_version.sh"
    )
    assert not re.search(r"^\s*RUNNER_VERSION=", text, re.MULTILINE), (
        f"{installer} sets RUNNER_VERSION itself; the pin belongs in _runner_version.sh"
    )


def test_renovate_manages_the_pin_from_github_releases():
    m = _runner_manager()
    assert m["customType"] == "regex"
    assert m["datasourceTemplate"] == "github-releases"
    # Release tags are v2.339.1; the pin is 2.339.1.
    assert re.fullmatch(_js_to_py(m["extractVersionTemplate"]), "v2.339.1").group(
        "version"
    ) == ("2.339.1")

    # The manager's file pattern finds _runner_version.sh, and nothing else in
    # the repo, so there is no second pin for it to leave behind.
    patterns = [re.compile(p.strip("/")) for p in m["managerFilePatterns"]]
    tracked = subprocess.run(
        ["git", "-C", str(REPO), "ls-files"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    matched = [f for f in tracked if any(p.search(f) for p in patterns)]
    assert matched == ["_runner_version.sh"]

    # Its match string reads the same version bash does.
    text = HELPER.read_text()
    values = [
        mo.group("currentValue")
        for s in m["matchStrings"]
        for mo in re.finditer(_js_to_py(s), text)
    ]
    assert values == [pinned_version()]
