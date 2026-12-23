"""Publish the output folder to a GitHub Pages repository.

Credentials come from the environment and never touch the repository's
config or the command line:

``PAGES_DEPLOY_KEY``  path to an SSH private key with write access (SSH remotes)
``PAGES_TOKEN``       a token with contents:write on the repository (HTTPS remotes)
``PAGES_KNOWN_HOSTS`` optional known_hosts file; GitHub's keys are fetched if unset
"""

from __future__ import annotations

import base64
import json
import logging
import os
import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit

import httpx

from .spec import Publish

log = logging.getLogger(__name__)

GIT_TIMEOUT = 180
GITHUB_META = "https://api.github.com/meta"


class PublishError(Exception):
    """The feeds could not be pushed."""


@dataclass
class PublishResult:
    pushed: bool
    commit: str | None
    message: str


def _redact(text: str, secrets: list[str]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text


class _Git:
    def __init__(self, cwd: Path, env: dict[str, str], secrets: list[str]) -> None:
        self.cwd = cwd
        self.env = env
        self.secrets = secrets

    def __call__(self, *args: str, check: bool = True, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        try:
            done = subprocess.run(
                ["git", *args], cwd=cwd or self.cwd, env=self.env, capture_output=True, text=True, timeout=GIT_TIMEOUT
            )
        except FileNotFoundError as exc:
            raise PublishError("git is not installed") from exc
        except subprocess.TimeoutExpired as exc:
            raise PublishError(f"git {args[0]} timed out after {GIT_TIMEOUT}s") from exc
        if check and done.returncode != 0:
            detail = _redact((done.stderr or done.stdout).strip(), self.secrets)
            raise PublishError(f"git {args[0]} failed: {detail.splitlines()[-1] if detail else 'no output'}")
        return done


def _is_github_ssh(repo: str) -> bool:
    return repo.startswith(("git@github.com:", "ssh://git@github.com/"))


def github_known_hosts(cache: Path, fetch=httpx.get) -> Path:
    """GitHub's SSH host keys from its API (authenticated by TLS), cached on disk."""
    if cache.exists() and cache.stat().st_size > 0:
        return cache
    try:
        response = fetch(GITHUB_META, headers={"Accept": "application/vnd.github+json"}, timeout=20)
        response.raise_for_status()
        keys = response.json()["ssh_keys"]
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        raise PublishError(
            f"could not fetch GitHub's SSH host keys ({type(exc).__name__}); set PAGES_KNOWN_HOSTS to a known_hosts file"
        ) from exc
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text("".join(f"github.com {key}\n" for key in keys), encoding="utf-8")
    return cache


def _git_env(config: Publish, work_dir: Path, environ: Mapping[str, str]) -> tuple[dict[str, str], list[str]]:
    env = dict(environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    secrets: list[str] = []
    key = environ.get("PAGES_DEPLOY_KEY")
    token = environ.get("PAGES_TOKEN")
    if config.repo.startswith(("git@", "ssh://")):
        options = ["-o BatchMode=yes", "-o IdentitiesOnly=yes"]
        if key:
            if not Path(key).is_file():
                raise PublishError(f"PAGES_DEPLOY_KEY points at {key}, which is not a file")
            options.insert(0, f"-i '{key}'")
        known = environ.get("PAGES_KNOWN_HOSTS")
        if not known and _is_github_ssh(config.repo):
            known = str(github_known_hosts(work_dir / "known_hosts"))
        if known:
            options += [f"-o UserKnownHostsFile='{known}'", "-o StrictHostKeyChecking=yes"]
        env["GIT_SSH_COMMAND"] = "ssh " + " ".join(options)
    elif config.repo.startswith("https://") and token:
        parts = urlsplit(config.repo)
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        secrets += [token, basic]
        # Passed through the environment so the token is in neither argv nor .git/config.
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = f"http.{parts.scheme}://{parts.netloc}/.extraheader"
        env["GIT_CONFIG_VALUE_0"] = f"AUTHORIZATION: basic {basic}"
    return env, secrets


def _checkout(git: _Git, config: Publish, repo_dir: Path) -> None:
    """Leave ``repo_dir`` as a clean checkout of the remote branch (or a new orphan branch)."""
    if repo_dir.exists():
        shutil.rmtree(repo_dir)
    repo_dir.parent.mkdir(parents=True, exist_ok=True)
    cloned = git("clone", "--depth", "1", "--branch", config.branch, "--single-branch", config.repo, str(repo_dir), check=False, cwd=repo_dir.parent)
    if cloned.returncode == 0:
        return
    # Either the branch does not exist yet (or the repo is empty), or the remote is unreachable.
    probe = git("ls-remote", config.repo, cwd=repo_dir.parent)
    if any(line.endswith(f"refs/heads/{config.branch}") for line in probe.stdout.splitlines()):
        detail = _redact((cloned.stderr or "").strip(), git.secrets)
        raise PublishError(f"git clone failed: {detail.splitlines()[-1] if detail else 'no output'}")
    if repo_dir.exists():
        shutil.rmtree(repo_dir)
    repo_dir.mkdir(parents=True)
    git("init", "--quiet")
    git("checkout", "--orphan", config.branch)
    git("remote", "add", "origin", config.repo)


_STARTER_FILES = frozenset({"readme", "readme.md", "license", "license.md", ".gitignore", ".nojekyll", "cname"})
"""What a newly created repository may hold; a branch with only these is free to take over."""


def _refuse_foreign_branch(repo_dir: Path, config: Publish) -> None:
    """Publishing replaces everything on the branch, so it must be a feeds branch or a new one.

    The feeds can share a repository with other work (this project's own code, say) as long as
    they have a branch to themselves. Pointing ``branch`` at the other work would replace it.
    """
    held = [entry.name for entry in repo_dir.iterdir() if entry.name != ".git"]
    if (repo_dir / "all.ics").exists() or all(name.lower() in _STARTER_FILES for name in held):
        return
    raise PublishError(
        f"branch {config.branch!r} of the Pages repository holds files that are not show feeds; "
        "publishing replaces everything on the branch, so nothing was pushed. Give the feeds a branch of their own."
    )


def _sync(out_dir: Path, repo_dir: Path, config: Publish) -> None:
    for entry in repo_dir.iterdir():
        if entry.name == ".git" or (entry.name == "CNAME" and not config.cname):
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    for entry in out_dir.iterdir():
        if entry.name in (".git", "CNAME") or entry.name.endswith(".tmp"):
            continue
        target = repo_dir / entry.name
        if entry.is_dir():
            shutil.copytree(entry, target, ignore=shutil.ignore_patterns("*.tmp"))
        else:
            shutil.copy2(entry, target)
    if config.cname:
        (repo_dir / "CNAME").write_text(config.cname.strip() + "\n", encoding="utf-8")


def publish(config: Publish, out_dir: Path, work_dir: Path, now: datetime, environ: Mapping[str, str] | None = None) -> PublishResult:
    """Push the contents of ``out_dir`` to the Pages repository if anything changed."""
    if not out_dir.is_dir() or not (out_dir / "all.ics").exists():
        raise PublishError(f"{out_dir} holds no rendered feeds to publish")
    environ = os.environ if environ is None else environ
    env, secrets = _git_env(config, work_dir, environ)
    repo_dir = work_dir / "pages-repo"
    git = _Git(repo_dir, env, secrets)
    _checkout(git, config, repo_dir)
    _refuse_foreign_branch(repo_dir, config)
    _sync(out_dir, repo_dir, config)
    git("add", "--all")
    if not git("status", "--porcelain").stdout.strip():
        return PublishResult(False, None, "no changes to publish")
    message = f"Update show feeds {now.strftime('%Y-%m-%d %H:%M')} UTC"
    git("-c", f"user.name={config.commit_name}", "-c", f"user.email={config.commit_email}", "commit", "--quiet", "-m", message)
    git("push", "origin", f"HEAD:refs/heads/{config.branch}")
    commit = git("rev-parse", "--short", "HEAD").stdout.strip()
    where = f" to {config.base_url}" if config.base_url else ""
    return PublishResult(True, commit, f"pushed {commit}{where}")


def describe(result: PublishResult) -> dict[str, object]:
    return json.loads(json.dumps({"pushed": result.pushed, "commit": result.commit, "message": result.message}))
