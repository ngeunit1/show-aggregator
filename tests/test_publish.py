"""Publishing, against a local bare repository standing in for the Pages remote."""

import os
import subprocess

import pytest

from show_aggregator.publish import PublishError, _git_env, github_known_hosts, publish
from show_aggregator.spec import Publish

from conftest import NOW


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


@pytest.fixture
def remote(tmp_path):
    path = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "--quiet", "--initial-branch=main", str(path)], check=True)
    return path


@pytest.fixture
def out(tmp_path):
    out_dir = tmp_path / "out"
    (out_dir / "venues").mkdir(parents=True)
    (out_dir / "all.ics").write_text("BEGIN:VCALENDAR\nEND:VCALENDAR\n")
    (out_dir / "venues" / "club.ics").write_text("BEGIN:VCALENDAR\nEND:VCALENDAR\n")
    (out_dir / "index.html").write_text("<html></html>")
    (out_dir / ".nojekyll").write_text("")
    (out_dir / "all.ics.tmp").write_text("half written")
    return out_dir


ENV = {"PATH": os.environ["PATH"], "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1"}


def files(remote, branch="main"):
    return sorted(git("ls-tree", "-r", "--name-only", branch, cwd=remote).split())


def test_first_publish_creates_the_branch(remote, out, tmp_path):
    config = Publish(repo=str(remote), base_url="https://someone.github.io/feeds")
    result = publish(config, out, tmp_path / "work", NOW, ENV)
    assert result.pushed and result.commit and "https://someone.github.io/feeds" in result.message
    assert files(remote) == [".nojekyll", "all.ics", "index.html", "venues/club.ics"]  # no .tmp leftovers
    log = git("log", "-1", "--format=%an <%ae> %s", "main", cwd=remote).strip()
    assert log == "Show Aggregator <show-aggregator@users.noreply.github.com> Update show feeds 2026-12-22 15:00 UTC"


def test_nothing_is_pushed_when_nothing_changed(remote, out, tmp_path):
    config = Publish(repo=str(remote))
    publish(config, out, tmp_path / "work", NOW, ENV)
    result = publish(config, out, tmp_path / "work", NOW, ENV)
    assert not result.pushed and result.message == "no changes to publish"
    assert git("rev-list", "--count", "main", cwd=remote).strip() == "1"


def test_changes_and_removals_are_published(remote, out, tmp_path):
    config = Publish(repo=str(remote))
    publish(config, out, tmp_path / "work", NOW, ENV)
    (out / "venues" / "club.ics").unlink()
    (out / "venues" / "barn.ics").write_text("BEGIN:VCALENDAR\nEND:VCALENDAR\n")
    assert publish(config, out, tmp_path / "work", NOW, ENV).pushed
    assert files(remote) == [".nojekyll", "all.ics", "index.html", "venues/barn.ics"]
    assert git("rev-list", "--count", "main", cwd=remote).strip() == "2"


def test_cname_is_written_when_configured_and_preserved_when_not(remote, out, tmp_path):
    publish(Publish(repo=str(remote), cname="shows.example.org"), out, tmp_path / "work", NOW, ENV)
    assert git("show", "main:CNAME", cwd=remote).strip() == "shows.example.org"
    (out / "index.html").write_text("<html>changed</html>")
    publish(Publish(repo=str(remote)), out, tmp_path / "work", NOW, ENV)
    assert "CNAME" in files(remote)  # a CNAME set up by hand in the repository survives


def test_publishing_to_another_branch_leaves_main_alone(remote, out, tmp_path):
    publish(Publish(repo=str(remote)), out, tmp_path / "work", NOW, ENV)
    publish(Publish(repo=str(remote), branch="gh-pages"), out, tmp_path / "work", NOW, ENV)
    assert files(remote, "gh-pages") == files(remote, "main")


def test_missing_feeds_or_an_unreachable_remote_are_errors(out, tmp_path):
    with pytest.raises(PublishError, match="no rendered feeds"):
        publish(Publish(repo=str(tmp_path / "x.git")), tmp_path / "empty", tmp_path / "work", NOW, ENV)
    with pytest.raises(PublishError):
        publish(Publish(repo=str(tmp_path / "does-not-exist.git")), out, tmp_path / "work", NOW, ENV)


def test_a_token_reaches_git_through_the_environment_only(tmp_path):
    config = Publish(repo="https://github.com/someone/feeds.git")
    env, secrets = _git_env(config, tmp_path, {"PAGES_TOKEN": "s3cret-token", "PATH": "/usr/bin"})
    assert env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraheader"
    assert env["GIT_CONFIG_VALUE_0"].startswith("AUTHORIZATION: basic ") and "s3cret-token" in secrets
    assert env["GIT_TERMINAL_PROMPT"] == "0"


def test_ssh_publishing_pins_githubs_host_keys(tmp_path):
    key = tmp_path / "deploy_key"
    key.write_text("not a real key")

    class Meta:
        def raise_for_status(self):
            pass

        def json(self):
            return {"ssh_keys": ["ssh-ed25519 AAAAexample"]}

    hosts = github_known_hosts(tmp_path / "known_hosts", fetch=lambda *a, **k: Meta())
    assert hosts.read_text() == "github.com ssh-ed25519 AAAAexample\n"
    config = Publish(repo="git@github.com:someone/feeds.git")
    env, _ = _git_env(config, tmp_path, {"PAGES_DEPLOY_KEY": str(key), "PAGES_KNOWN_HOSTS": str(hosts)})
    command = env["GIT_SSH_COMMAND"]
    assert f"-i '{key}'" in command and "StrictHostKeyChecking=yes" in command and f"UserKnownHostsFile='{hosts}'" in command
    with pytest.raises(PublishError, match="not a file"):
        _git_env(config, tmp_path, {"PAGES_DEPLOY_KEY": str(tmp_path / "missing")})


def test_host_keys_fail_closed_when_github_cannot_be_reached(tmp_path):
    import httpx

    def unreachable(*args, **kwargs):
        raise httpx.ConnectError("no network")

    with pytest.raises(PublishError, match="PAGES_KNOWN_HOSTS"):
        github_known_hosts(tmp_path / "known_hosts", fetch=unreachable)


def test_a_branch_that_holds_other_work_is_never_replaced(remote, out, tmp_path):
    # The feeds may share a repository with the project's code, on a branch of their own.
    work = tmp_path / "code"
    git("clone", "--quiet", str(remote), str(work), cwd=tmp_path)
    (work / "pyproject.toml").write_text("[project]\n")
    (work / "README.md").write_text("# code\n")
    git("add", "--all", cwd=work)
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "--quiet", "-m", "code", cwd=work)
    git("push", "--quiet", "origin", "HEAD:refs/heads/main", cwd=work)
    with pytest.raises(PublishError, match="not show feeds"):
        publish(Publish(repo=str(remote), branch="main"), out, tmp_path / "work", NOW, ENV)
    assert files(remote) == ["README.md", "pyproject.toml"]
    result = publish(Publish(repo=str(remote), branch="gh-pages"), out, tmp_path / "work", NOW, ENV)
    assert result.pushed and "all.ics" in files(remote, "gh-pages") and files(remote) == ["README.md", "pyproject.toml"]


def test_a_new_repository_with_only_a_readme_can_be_taken_over(remote, out, tmp_path):
    work = tmp_path / "fresh"
    git("clone", "--quiet", str(remote), str(work), cwd=tmp_path)
    (work / "README.md").write_text("# feeds\n")
    git("add", "--all", cwd=work)
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "--quiet", "-m", "start", cwd=work)
    git("push", "--quiet", "origin", "HEAD:refs/heads/main", cwd=work)
    assert publish(Publish(repo=str(remote)), out, tmp_path / "work", NOW, ENV).pushed
    assert "all.ics" in files(remote) and "README.md" not in files(remote)
