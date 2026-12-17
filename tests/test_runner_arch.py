"""Tests for _runner_arch.sh and the installers' use of it.

Both installers used to hardcode one runner build — linux-x64 and osx-arm64 — so
an ARM Linux machine or an Intel Mac downloaded a runner it could not execute,
and the install died at config.sh. They also passed OS and architecture through
--labels, which on the wrong hardware adds a custom label that can route jobs to
the wrong machine; the runner already applies the real ones as default labels.
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
HELPER = REPO / "_runner_arch.sh"
# The installers source this too; a kit without it dies before the arch check.
RENDER = REPO / "_render.sh"
# And the one runner version pin.
VERSION = REPO / "_runner_version.sh"
BASH = shutil.which("bash")
INSTALLERS = ["install-linux.sh", "install.sh"]


def _stub(path, body):
    path.write_text(f"#!{BASH}\n{body}\n")
    path.chmod(0o755)


def _bin(tmp_path, machine, arm64_hw=None):
    """A PATH with a stub uname and, optionally, a stub sysctl answering
    hw.optional.arm64 — plus the real tools the installer block needs."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    _stub(bindir / "uname", f"echo {machine}")
    if arm64_hw is not None:
        _stub(
            bindir / "sysctl", f'[ "$*" = "-n hw.optional.arm64" ] && echo {arm64_hw}'
        )
    for tool in ("dirname", "sed"):
        (bindir / tool).symlink_to(shutil.which(tool))
    return bindir


def _runner_build(tmp_path, os_name, machine, arm64_hw=None):
    return subprocess.run(
        [BASH, "-c", f'. "{HELPER}"; runner_build {os_name}'],
        env={"PATH": str(_bin(tmp_path, machine, arm64_hw))},
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )


@pytest.mark.parametrize(
    "os_name,machine,arm64_hw,expected",
    [
        ("linux", "x86_64", None, "linux-x64"),
        ("linux", "amd64", None, "linux-x64"),
        ("linux", "aarch64", None, "linux-arm64"),
        ("osx", "arm64", "1", "osx-arm64"),
        ("osx", "x86_64", None, "osx-x64"),
        ("osx", "x86_64", "0", "osx-x64"),
        ("osx", "x86_64", "1", "osx-arm64"),  # a Rosetta shell on Apple silicon
    ],
)
def test_runner_build_matches_the_machine(
    tmp_path, os_name, machine, arm64_hw, expected
):
    r = _runner_build(tmp_path, os_name, machine, arm64_hw)
    assert (r.returncode, r.stdout.strip(), r.stderr) == (0, expected, "")


def test_every_build_runner_build_prints_is_in_runner_builds(tmp_path):
    """check-runner-release.sh checks the release only for RUNNER_BUILDS; a
    build the case can print but the list leaves out would go unchecked."""
    builds = subprocess.run(
        [BASH, "-c", f'. "{HELPER}"; echo "${{RUNNER_BUILDS[@]}}"'],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    machines = ["x86_64", "amd64", "aarch64", "arm64", "armv7l", "armv6l", "i686"]
    printed = set()
    for os_name in ("linux", "osx"):
        for machine in machines:
            for hw in (None, "0", "1"):
                d = tmp_path / f"{os_name}-{machine}-{hw}"
                d.mkdir()
                r = _runner_build(d, os_name, machine, hw)
                if r.returncode == 0:
                    printed.add(r.stdout.strip())
    assert printed == set(builds)


@pytest.mark.parametrize(
    "os_name,machine",
    [("linux", "riscv64"), ("linux", "armv7l"), ("linux", "armv6l"), ("osx", "armv7l")],
)
def test_runner_build_refuses_a_machine_with_no_build(tmp_path, os_name, machine):
    r = _runner_build(tmp_path, os_name, machine)
    assert (r.returncode, r.stdout) == (1, "")


def _configuration(tmp_path, installer, machine, arm64_hw=None):
    """Run the installer's real Configuration block — its header through the
    Helpers header — against a stub uname, with $0 set to the copied installer
    exactly as when it runs (SCRIPT_DIR comes from $0), and print RUNNER_URL."""
    kit = tmp_path / "kit"
    kit.mkdir()
    shutil.copy(REPO / installer, kit / installer)
    shutil.copy(HELPER, kit / "_runner_arch.sh")
    shutil.copy(RENDER, kit / "_render.sh")
    shutil.copy(VERSION, kit / "_runner_version.sh")
    script = (
        'source <(sed -n "/^# ── Configuration/,/^# ── Helpers/p" "$0") && '
        'echo "$RUNNER_URL"'
    )
    return subprocess.run(
        [BASH, "-c", script, str(kit / installer)],
        env={"PATH": str(_bin(tmp_path, machine, arm64_hw))},
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )


@pytest.mark.parametrize(
    "installer,machine,build",
    [
        ("install-linux.sh", "aarch64", "linux-arm64"),
        ("install-linux.sh", "x86_64", "linux-x64"),
        ("install.sh", "x86_64", "osx-x64"),
        ("install.sh", "arm64", "osx-arm64"),
    ],
)
def test_installer_downloads_the_build_for_this_machine(
    tmp_path, installer, machine, build
):
    r = _configuration(tmp_path, installer, machine)
    assert (r.returncode, r.stderr) == (0, ""), r.stderr
    v = subprocess.run(
        [BASH, "-c", f'. "{VERSION}" && echo "$RUNNER_VERSION"'],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert f"/v{v}/actions-runner-{build}-{v}.tar.gz" in r.stdout


def test_installer_stops_clearly_on_an_unsupported_machine(tmp_path):
    r = _configuration(tmp_path, "install-linux.sh", "riscv64")
    assert r.returncode == 1
    assert "no Linux build for riscv64" in r.stderr
    # It must be runner_build refusing the machine — not the helper failing to
    # load, which produces the same final message.
    assert "command not found" not in r.stderr
    assert "No such file" not in r.stderr


@pytest.mark.parametrize("installer", INSTALLERS)
def test_installer_does_not_pass_os_or_arch_labels(installer):
    """An actual --labels argument, not a mention in a comment."""
    text = (REPO / installer).read_text()
    assert not re.search(r"^\s*--labels\s", text, re.MULTILINE)


@pytest.mark.parametrize("installer", INSTALLERS)
def test_installer_registers_with_the_hosts_extra_labels(installer):
    """A fresh runner must register with runners.toml's labels, as reregister()
    does, or it misses label-routed jobs until a later pass adds them."""
    text = (REPO / installer).read_text()
    assert 'CONFIG_FLAGS+=(--labels "$EXTRA_LABELS")' in text
    assert re.search(
        r'--unattended \\\n\s*\$\{CONFIG_FLAGS\[@\]\+"\$\{CONFIG_FLAGS\[@\]\}"\}', text
    )


@pytest.mark.parametrize("installer", INSTALLERS)
def test_installer_registers_a_pool_runner_with_only_its_label(installer):
    """POOL_LABEL (apply.py, from a host's pools table) gives the runner its own
    dir and name stem and no default labels, so `runs-on: self-hosted` never
    lands on it."""
    text = (REPO / installer).read_text()
    assert 'STEM="${REPO_NAME}${POOL_LABEL:+-$POOL_LABEL}"' in text
    assert 'CONFIG_FLAGS+=(--no-default-labels --labels "$POOL_LABEL")' in text
    assert 'RUNNER_DIR="$BASE_DIR/${STEM}-${i}"' in text
    assert "${REPO_NAME}-${i}" not in text
    # A pool job skips the job-started OrbStack check from its very first job.
    assert re.search(
        r'if \[\[ -n "\$\{POOL_LABEL:-\}" \]\]; then\n\s*echo "CONTAINER_RUNTIME=none" >>"\$RUNNER_DIR/.env"',
        text,
    )
