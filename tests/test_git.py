import base64

import pytest

from harness import git
from harness.exec_target import LocalTarget

from .conftest import git as sh_git


@pytest.mark.parametrize("url,slug", [
    ("https://github.com/o/r.git", "github.com/o/r"),
    ("https://github.com/o/r", "github.com/o/r"),
    ("https://x-access-token:abc@github.com/o/r.git", "github.com/o/r"),
    ("git@github.com:o/r.git", "github.com/o/r"),
    ("ssh://git@git.example.com:2222/o/r.git", "git.example.com/o/r"),
    ("/srv/git/r.git", None),
    ("file:///srv/git/r.git", None),
])
def test_repo_slug(url, slug):
    assert git.repo_slug(url) == slug


def test_redact_url():
    assert git.redact_url("https://user:tok@github.com/o/r") == "https://github.com/o/r"
    assert git.redact_url("git@github.com:o/r.git") == "git@github.com:o/r.git"


def test_auth_args_only_for_https_with_token(monkeypatch):
    assert git.auth_args("https://github.com/o/r") == ()
    monkeypatch.setenv("GH_TOKEN", "sekret")
    assert git.auth_args("git@github.com:o/r.git") == ()
    flag, value = git.auth_args("https://github.com/o/r")
    assert flag == "-c"
    assert base64.b64decode(value.rsplit(" ", 1)[1]).decode() == "x-access-token:sekret"


def test_harness_token_wins(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "gh")
    monkeypatch.setenv("HARNESS_GIT_TOKEN", "harness")
    assert git.token() == "harness"


def test_token_never_in_errors(monkeypatch, origin, tmp_path):
    from harness.config import HarnessConfig

    monkeypatch.setenv("LOCAL_TOKEN", "sekret-token")  # a forge's token, sent to its host alone
    work = tmp_path / "work"
    sh_git(tmp_path, "clone", "-q", str(origin), str(work))
    target = LocalTarget(repo=str(work))
    auth = git.auth_args("https://127.0.0.1:9/o/r", HarnessConfig(forges=("local=https://127.0.0.1:9",)))
    assert auth  # sent, so there is something to keep out of the error
    with pytest.raises(git.GitError) as err:
        git.run(target, "push", "https://127.0.0.1:9/o/r", "main", auth=auth)
    message = str(err.value)
    assert "sekret-token" not in message
    assert base64.b64encode(b"x-access-token:sekret-token").decode() not in message
    # ...and the header is never written into the repo's config.
    assert "extraheader" not in (work / ".git" / "config").read_text().lower()


def test_clone_start_and_sync(origin, tmp_path):
    target = LocalTarget(repo=str(tmp_path / "nested" / "repo"))
    assert not git.is_repo(target)
    git.clone(target, str(origin))
    assert git.is_repo(target)
    assert "Created harness/t" in git.start_branch(target, "harness/t", base="main", remote="origin")
    (tmp_path / "nested" / "repo" / "f").write_text("x")
    git.commit_all(target, "work")
    git.push(target, "harness/t", remote="origin")

    fresh = LocalTarget(repo=str(tmp_path / "fresh"))
    git.clone(fresh, str(origin))
    assert git.remote_has_branch(fresh, "harness/t", remote="origin")
    assert "up to date" in git.sync_branch(fresh, "harness/t", remote="origin")
    assert git.current_branch(fresh) == "harness/t"
    assert (tmp_path / "fresh" / "f").read_text() == "x"


def pushed_then_rebased(origin, tmp_path):
    """A branch pushed with one commit, then rebased onto a main that has moved: its pushed commit is rewritten."""
    work = tmp_path / "work"
    sh_git(tmp_path, "clone", "-q", str(origin), str(work))
    target = LocalTarget(repo=str(work))
    git.start_branch(target, "harness/t", base="main", remote="origin")
    (work / "f").write_text("ours\n")
    git.commit_all(target, "work")
    git.push(target, "harness/t", remote="origin")
    other = tmp_path / "other"
    sh_git(tmp_path, "clone", "-q", str(origin), str(other))
    (other / "main.txt").write_text("moved\n")
    sh_git(other, "add", "-A")
    sh_git(other, "commit", "-qm", "main moves on")
    sh_git(other, "push", "-q", "origin", "main")
    sh_git(work, "fetch", "-q", "origin", "main")
    sh_git(work, "rebase", "-q", "origin/main")
    (work / "f").write_text("ours, finished\n")
    git.commit_all(target, "finish")
    return target, work, other


def test_a_rebased_branch_is_pushed_by_joining_the_commits_it_rewrote(origin, tmp_path, monkeypatch):
    target, work, _ = pushed_then_rebased(origin, tmp_path)
    for name in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL"):
        monkeypatch.delenv(name, raising=False)  # they would win over the identity given here
    old, tree = git.run(target, "rev-parse", "origin/harness/t"), git.run(target, "rev-parse", "HEAD^{tree}")
    assert "had been rewritten here" in git.push(target, "harness/t", remote="origin", name="bot", email="bot@example.com")
    pushed = git.run(LocalTarget(repo=str(origin)), "rev-parse", "harness/t")
    assert pushed == git.run(target, "rev-parse", "HEAD")
    assert git.run(target, "rev-parse", "HEAD^{tree}") == tree  # the files are what the rebase left
    assert git.run(target, "rev-parse", "HEAD^2") == old
    assert git.run(target, "log", "-1", "--format=%an <%ae>") == "bot <bot@example.com>"
    assert git.run(target, "diff", "--name-only", "origin/main...HEAD") == "f"  # what the PR shows


def test_a_rebased_branch_someone_else_pushed_to_is_left_for_a_person(origin, tmp_path):
    target, work, other = pushed_then_rebased(origin, tmp_path)
    sh_git(other, "fetch", "-q", "origin", "harness/t")
    sh_git(other, "switch", "-q", "harness/t")
    (other / "theirs").write_text("a fix\n")
    sh_git(other, "add", "-A")
    sh_git(other, "commit", "-qm", "a person's fix")
    sh_git(other, "push", "-q", "origin", "harness/t")
    head = git.run(target, "rev-parse", "HEAD")
    with pytest.raises(git.GitError, match="rejected"):
        git.push(target, "harness/t", remote="origin")
    assert git.run(target, "rev-parse", "HEAD") == head


def test_a_push_refused_for_another_reason_is_not_joined(origin, tmp_path):
    work = tmp_path / "work"
    sh_git(tmp_path, "clone", "-q", str(origin), str(work))
    target = LocalTarget(repo=str(work))
    git.start_branch(target, "harness/t", base="main", remote="origin")
    (work / "f").write_text("1")
    git.commit_all(target, "one")
    git.push(target, "harness/t", remote="origin")
    (work / "f").write_text("2")
    git.commit_all(target, "two")
    head = git.run(target, "rev-parse", "HEAD")
    hook = origin / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho 'not today' >&2\nexit 1\n")
    hook.chmod(0o755)
    with pytest.raises(git.GitError, match="not today"):
        git.push(target, "harness/t", remote="origin")
    assert git.run(target, "rev-parse", "HEAD") == head
