#!/usr/bin/env python3
"""Resolve and parse the fleet config (runners.toml).

Path order:
  1. explicit argument / --config
  2. $ACTIONS_RUNNER_CONFIG
  3. $XDG_CONFIG_HOME/actions-runner/runners.toml
  4. ~/.config/actions-runner/runners.toml
"""

from __future__ import annotations

import os
import re
import socket
import tomllib
from collections import namedtuple
from pathlib import Path

HostConfig = namedtuple(
    "HostConfig",
    [
        "counts",
        "ci_slots",
        "e2e_workers",
        "work_root",
        "labels",
        "container_runtime",
        "slot_gated_repos",
        "pools",
        "repos",
    ],
    defaults=({},),
)


class _HostConfig(HostConfig):
    __slots__ = ()

    def repo(self, repo: str) -> "RepoSettings":
        """This repo's own labels and .env keys; empty when it has none."""
        return self.repos.get(repo, RepoSettings((), {}))


# A repo's own settings, from runners.toml's `[repos."owner/repo"]`: extra
# GitHub labels and extra .env keys for its main runners on every host (never
# its label-only pools). `{dir}` in an env value is the runner's own directory.
RepoSettings = namedtuple("RepoSettings", ["labels", "env"])

# .env keys the fleet tool writes itself; a repo may not set them.
MANAGED_ENV = frozenset(
    {
        "TMPDIR",
        "CI_SLOTS",
        "E2E_WORKERS_OVERRIDE",
        "CONTAINER_RUNTIME",
        "CI_PG_PORT",
        "PYTEST_XDIST_AUTO_NUM_WORKERS",
        "LANG",
        "RUNNER_WORK_MOUNT",
        # The hooks find their files and the runner's _tmp through these.
        "HOME",
        "PATH",
        "USER",
    }
)
_ENV_KEY_RE = r"^[A-Z_][A-Z0-9_]*$"
_LABEL_RE = r"^[\w.-]+$"

CONTAINER_RUNTIMES = frozenset({"orbstack"})

# Host-table keys that are not owner/repo counts. ollama_serve is owned by
# ollama_serve.py, not by apply.py, so it is popped here.
_HOST_RESERVED = (
    "ci_slots",
    "e2e_workers",
    "work_root",
    "labels",
    "container_runtime",
    "ollama_serve",
    "pools",
)

_REPO_RE = r"^[^/]+/[^/]+$"
_POOL_LABEL_RE = r"^[A-Za-z][A-Za-z0-9_.-]*$"
# The runner's own default labels. A pool carrying one would take the very
# `runs-on: self-hosted` jobs it registers with --no-default-labels to avoid.
_DEFAULT_LABELS = frozenset(
    {"self-hosted", "linux", "macos", "windows", "x64", "arm", "arm64"}
)


def resolve_config_path(*, explicit=None, env=None, home=None) -> Path:
    if explicit:
        return Path(explicit)
    environ = env if env is not None else os.environ
    if environ.get("ACTIONS_RUNNER_CONFIG"):
        return Path(environ["ACTIONS_RUNNER_CONFIG"])
    xdg = environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / "actions-runner" / "runners.toml"
    base = Path(home) if home is not None else Path.home()
    return base / ".config" / "actions-runner" / "runners.toml"


def _default_ci_slots() -> int:
    cores = os.cpu_count() or 8
    return max(1, (cores - 4) // 6)


def load_host(config_path: Path, host: str) -> HostConfig:
    if not Path(config_path).is_file():
        raise SystemExit(f"error: {config_path} not found")
    with Path(config_path).open("rb") as f:
        cfg = tomllib.load(f)

    fleet = cfg.get("fleet") or {}
    gated = fleet.get("slot_gated_repos", [])
    if gated is None:
        gated = []
    if not isinstance(gated, list) or not all(isinstance(x, str) for x in gated):
        raise SystemExit(
            "error: fleet.slot_gated_repos must be a list of repo names "
            f"(the trailing path component), got {gated!r}"
        )
    slot_gated_repos = tuple(gated)

    hosts = cfg.get("hosts", {})
    if host not in hosts:
        known = ", ".join(sorted(hosts)) or "(none)"
        raise SystemExit(
            f"error: no entry for host '{host}' in {Path(config_path).name}.\n"
            f"  known hosts: {known}\n"
            f"  override with APPLY_HOST=<name> if needed"
        )
    entry = dict(hosts[host])

    ci_slots = entry.pop("ci_slots", None)
    if ci_slots is not None and (not isinstance(ci_slots, int) or ci_slots < 1):
        raise SystemExit(
            f"error: ci_slots for host '{host}' must be a positive integer, "
            f"got {ci_slots!r}"
        )
    if ci_slots is None:
        ci_slots = _default_ci_slots()

    e2e_workers = entry.pop("e2e_workers", None)
    if e2e_workers is not None and (
        not isinstance(e2e_workers, int) or e2e_workers < 1
    ):
        raise SystemExit(
            f"error: e2e_workers for host '{host}' must be a positive integer, "
            f"got {e2e_workers!r}"
        )

    work_root = entry.pop("work_root", None)
    if work_root is not None and (
        not isinstance(work_root, str) or not work_root.startswith("/")
    ):
        raise SystemExit(
            f"error: work_root for host '{host}' must be an absolute path string, "
            f"got {work_root!r}"
        )

    labels = entry.pop("labels", None)
    if labels is not None and (
        not isinstance(labels, list)
        or not all(isinstance(x, str) and re.match(_LABEL_RE, x) for x in labels)
    ):
        raise SystemExit(
            f"error: labels for host '{host}' must be a list of simple label "
            f"strings, got {labels!r}"
        )
    extra_labels = tuple(labels or ())

    container_runtime = entry.pop("container_runtime", None)
    if container_runtime is not None:
        if (
            not isinstance(container_runtime, str)
            or container_runtime not in CONTAINER_RUNTIMES
        ):
            allowed = ", ".join(sorted(CONTAINER_RUNTIMES))
            raise SystemExit(
                f"error: container_runtime for host '{host}' must be one of "
                f"{allowed}, got {container_runtime!r}"
            )

    entry.pop("ollama_serve", None)
    repos = _parse_repos(cfg.get("repos"))
    pools = _parse_pools(entry.pop("pools", None), host, entry, hosts, repos)

    out: dict[str, int] = {}
    for repo, count in entry.items():
        if not isinstance(count, int) or count < 0:
            raise SystemExit(
                f"error: {repo} count must be a non-negative integer, got {count!r}"
            )
        if not re.match(_REPO_RE, repo):
            raise SystemExit(f"error: repo '{repo}' must be in owner/repo form")
        out[repo] = count

    return _HostConfig(
        counts=out,
        ci_slots=ci_slots,
        e2e_workers=e2e_workers,
        work_root=work_root,
        labels=extra_labels,
        container_runtime=container_runtime,
        slot_gated_repos=slot_gated_repos,
        pools=pools,
        repos=repos,
    )


def _parse_repos(raw) -> dict[str, RepoSettings]:
    """{owner/repo: RepoSettings} from the top-level `repos` table."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise SystemExit(
            f"error: repos must be a table of owner/repo tables, got {raw!r}"
        )
    out: dict[str, RepoSettings] = {}
    for repo, table in raw.items():
        where = f'repos."{repo}"'
        if not re.match(_REPO_RE, repo):
            raise SystemExit(f"error: {where} must be in owner/repo form")
        if not isinstance(table, dict):
            raise SystemExit(f"error: {where} must be a table, got {table!r}")
        unknown = set(table) - {"labels", "env"}
        if unknown:
            raise SystemExit(
                f"error: {where}: unknown key(s) {', '.join(sorted(unknown))} "
                "(expected labels, env)"
            )
        labels = table.get("labels", [])
        if not isinstance(labels, list) or not all(
            isinstance(x, str) and re.match(_LABEL_RE, x) for x in labels
        ):
            raise SystemExit(
                f"error: {where}: labels must be a list of simple label strings, "
                f"got {labels!r}"
            )
        env = table.get("env", {})
        if not isinstance(env, dict):
            raise SystemExit(f"error: {where}: env must be a table, got {env!r}")
        for key, value in env.items():
            if not re.match(_ENV_KEY_RE, key):
                raise SystemExit(
                    f"error: {where}: env key '{key}' must be upper case letters, "
                    "digits and '_'"
                )
            if key in MANAGED_ENV or key.startswith("ACTIONS_RUNNER_"):
                raise SystemExit(
                    f"error: {where}: env key '{key}' is managed by the fleet tool"
                )
            if not isinstance(value, str) or "\n" in value:
                raise SystemExit(
                    f"error: {where}: env {key} must be a one-line string, got {value!r}"
                )
        out[repo] = RepoSettings(labels=tuple(labels), env=dict(env))
    return out


def _parse_pools(
    raw, host: str, repo_counts: dict, hosts: dict, repos: dict | None = None
) -> dict[str, dict[str, int]]:
    """{owner/repo: {label: count}} from a host's `pools` table.

    A pool's runners live in <repo_name>-<label>-<n>, so its label must start
    with a letter (keeping it apart from the main pool's <repo_name>-<n>), and
    that stem must not be any other repo's or pool's on this host. Its label must
    not be a default label or any host's `labels`, or `runs-on: <label>` would
    also reach ordinary runners.
    """
    if raw is None:
        return {}
    where = f"pools for host '{host}'"
    if not isinstance(raw, dict):
        raise SystemExit(
            f"error: {where} must be a table of owner/repo tables, got {raw!r}"
        )
    host_labels = {
        lbl.lower()
        for h in hosts.values()
        if isinstance(h, dict) and isinstance(h.get("labels"), list)
        for lbl in h["labels"]
        if isinstance(lbl, str)
    } | {lbl.lower() for settings in (repos or {}).values() for lbl in settings.labels}
    main_stems = {r.split("/")[-1].lower() for r in [*repo_counts, *raw]}
    pool_stems: set[str] = set()
    out: dict[str, dict[str, int]] = {}
    for repo, labels in raw.items():
        if not re.match(_REPO_RE, repo):
            raise SystemExit(f"error: {where}: '{repo}' must be in owner/repo form")
        if not isinstance(labels, dict):
            raise SystemExit(
                f"error: {where}: {repo} must be a table of label = count, got {labels!r}"
            )
        out[repo] = {}
        for label, count in labels.items():
            if not re.match(_POOL_LABEL_RE, label):
                raise SystemExit(
                    f"error: {where}: {repo} label '{label}' must start with a letter "
                    "and hold only letters, digits, '_', '.' and '-'"
                )
            if label.lower() in _DEFAULT_LABELS:
                raise SystemExit(
                    f"error: {where}: {repo} label '{label}' is a runner default label"
                )
            if label.lower() in host_labels:
                raise SystemExit(
                    f"error: {where}: {repo} label '{label}' is also in a host's or "
                    "a repo's labels, so ordinary runners would take its jobs"
                )
            if not isinstance(count, int) or isinstance(count, bool) or count < 0:
                raise SystemExit(
                    f"error: {where}: {repo} {label} count must be a non-negative "
                    f"integer, got {count!r}"
                )
            stem = f"{repo.split('/')[-1]}-{label}"
            if stem.lower() in main_stems or stem.lower() in pool_stems:
                raise SystemExit(
                    f"error: {where}: {repo} pool '{label}' would keep its runners in "
                    f"{stem}-<n>, which another repo or pool on this host also uses"
                )
            pool_stems.add(stem.lower())
            out[repo][label] = count
    return out


def this_host() -> str:
    return os.environ.get("APPLY_HOST") or socket.gethostname().split(".")[0]


def repos_for_this_host(*, host=None, config_path=None) -> list[str]:
    """Every `owner/repo` this host is meant to run runners for, count > 0.

    Convergence needs this to act per-repo on a host without being told which
    repos it serves — the disk reclaim in update-host.sh is the first caller.
    """
    path = resolve_config_path(explicit=config_path)
    cfg = load_host(path, host or this_host())
    return sorted(r for r, n in cfg.counts.items() if n > 0)


def container_runtime_for_this_host(*, host=None, config_path=None) -> str:
    """Return this host's container_runtime, or '' if unset / host unknown."""
    path = Path(config_path) if config_path else resolve_config_path()
    try:
        cfg = load_host(path, host or this_host())
    except SystemExit:
        return ""
    return cfg.container_runtime or ""


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Inspect the fleet config for this host.")
    ap.add_argument("--config", help="path to runners.toml")
    ap.add_argument("--host", help="host key (default: hostname -s / APPLY_HOST)")
    ap.add_argument(
        "--repos",
        action="store_true",
        help="print this host's owner/repo entries with a non-zero count",
    )
    ap.add_argument(
        "--container-runtime",
        action="store_true",
        help="print this host's container_runtime (empty if unset)",
    )
    args = ap.parse_args()
    if args.config:
        os.environ["ACTIONS_RUNNER_CONFIG"] = args.config
    if args.container_runtime:
        print(container_runtime_for_this_host(host=args.host, config_path=args.config))
    elif args.repos:
        for repo in repos_for_this_host(host=args.host, config_path=args.config):
            print(repo)
    else:
        ap.error("specify --container-runtime or --repos")
