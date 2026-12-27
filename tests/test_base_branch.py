"""The base branch merged into a task's (base_branch.py): as a burst resumes it, before its PR, and alone for a PR
that came to conflict while it waited (run --fix-conflict)."""

import json

import pytest

from harness import base_branch, cli, git
from harness.config import HarnessConfig
from harness.context import HarnessContext
from harness.exec_target import LocalTarget

from . import fake_llama
from .conftest import git as sh
from .test_agents import llama  # noqa: F401 -- the fixture

FINISH = {"tool": "finish_with_pr", "args": {"title": "Greet", "body": "Greets."}}
PAUSE = {"tool": "pause_for_review", "args": {"summary": "s", "next_step": "n"}}
DONE = {"text": "."}
PR = "https://github.com/me/proj/pull/7"
RESOLVE = ("git merge origin/main; printf 'both\\n' > README.md && git add README.md && "
           "git commit -qm 'Merge main, keeping both'")


def shell(command):
    return {"tool": "shell", "args": {"command": command}}


@pytest.fixture
def task(tmp_path, origin, llama, capsys):  # noqa: F811
    """A checkout, a way to merge something else into main meanwhile, and bursts on a scripted model."""

    class Task:
        work, bare = tmp_path / "work", origin

        def __init__(self):
            sh(tmp_path, "clone", "-q", str(origin), str(self.work))
            sh(tmp_path, "clone", "-q", str(origin), str(tmp_path / "other"))

        def land(self, name, text, subject="Another PR"):
            other = tmp_path / "other"
            (other / name).write_text(text)
            sh(other, "add", "-A")
            sh(other, "commit", "-qm", subject)
            sh(other, "push", "-q", "origin", "main")

        def landing(self, name, text):
            """The same, as a step of a burst: merged while it works."""
            other = tmp_path / "other"
            script = tmp_path / "land.sh"
            script.write_text(f"cd {other} && echo '{text}' > {name} && git add -A && git commit -qm Another "
                              "&& git push -q origin main\n")
            return shell(f"sh {script}")

        def burst(self, *args, steps=()):
            url, requests = llama([*steps, DONE])
            cli.main(["--provider", "llamacpp", "--base-url", url, "--repo", str(self.work), *args])
            self.out = capsys.readouterr().out
            self.requests = requests
            return json.loads(self.out.split("HARNESS_RESULT ", 1)[1].splitlines()[0])

        def start(self, *steps):
            return self.burst("start", "t", "--task", "Greet.", steps=steps)

        def prompt(self):
            return json.dumps(self.requests[0]["messages"][1])

        def answer(self, request):
            return fake_llama._text(self.requests[request]["messages"][-1]["content"])

        def pushed(self, path):
            return sh(origin, "show", f"harness/t:{path}")

        def mergeable(self):
            """Whether what is pushed has everything main has."""
            return sh(origin, "merge-base", "main", "harness/t") == sh(origin, "rev-parse", "main")

    return Task()


def test_a_resumed_burst_has_what_was_merged_meanwhile_and_is_told(task):
    task.start(shell("echo hi > greet.txt"), PAUSE)
    task.land("PLAN-NOTES.md", "Greet in French.\n", "Change the plan")
    task.burst("resume", "t", steps=[PAUSE])
    assert "Change the plan" in task.prompt() and "harness merged it into this branch" in task.prompt()
    assert task.mergeable() and task.pushed("PLAN-NOTES.md") == "Greet in French."
    task.burst("resume", "t", steps=[PAUSE])
    assert "harness merged it" not in task.prompt()  # nothing new: nothing said


def test_a_resumed_burst_that_conflicts_has_the_merge_as_its_first_job(task):
    task.start(shell("echo hi > README.md"), PAUSE)
    before = sh(task.work, "rev-parse", "HEAD")
    task.land("README.md", "bonjour\n", "Greet in French")
    task.burst("resume", "t", steps=[shell("git status --short; git rev-parse HEAD"), shell(RESOLVE), FINISH])
    assert "Do this before anything else" in task.prompt() and "- README.md" in task.prompt()
    assert "Greet in French" in task.prompt()
    assert before in task.answer(1) and "UU" not in task.answer(1)  # the branch as it was, the merge undone
    assert task.pushed("README.md") == "both" and task.mergeable()


def test_what_lands_while_a_burst_works_is_merged_before_its_check(task, monkeypatch):
    monkeypatch.setenv("HARNESS_CHECK_COMMAND", "test ! -f breaks.txt || { echo 'breaks.txt is here'; exit 1; }")
    result = task.start(shell("echo hi > greet.txt"), task.landing("breaks.txt", "x"), FINISH,
                        shell("git rm -q breaks.txt"), FINISH)
    assert "breaks.txt is here" in task.answer(3)  # the check ran on the two together
    assert result["state"] == "pushed_no_pr" and task.mergeable()  # the origin is a path: the end a PR would be


def test_finishing_with_a_conflict_is_refused_until_it_is_resolved(task):
    result = task.start(shell("echo hi > README.md"), task.landing("README.md", "bonjour"), FINISH,
                        shell("cat README.md; git status --short"), shell(RESOLVE), FINISH)
    refused = task.answer(3)
    assert "No PR yet" in refused and "- README.md" in refused and "git merge origin/main" in refused
    assert "hi" in task.answer(4) and "<<<<" not in task.answer(4)  # the work, committed, with no merge under way
    assert result["state"] == "pushed_no_pr" and task.pushed("README.md") == "both" and task.mergeable()


def test_a_conflict_never_resolved_ends_in_a_pause(task):
    result = task.start(shell("echo hi > README.md"), task.landing("README.md", "bonjour"), *[FINISH] * 6)
    assert result["state"] == "paused" and result["said"]["next_step"] == "Merge origin/main and resolve its conflicts."
    assert "don't finish again" not in task.answer(4) and "don't finish again" in task.answer(5)
    assert task.pushed("README.md") == "hi"


def test_a_merge_left_half_done_is_never_committed_with_its_markers(task):
    half = shell("git merge origin/main")
    task.start(shell("echo hi > README.md"), PAUSE)
    task.land("README.md", "bonjour\n")
    task.burst("resume", "t", steps=[half, FINISH, PAUSE])
    assert "the merge you started still has files in conflict:\n- README.md" in task.answer(2)
    assert task.pushed("README.md") == "hi" and not task.mergeable()  # paused: undone, and still to do
    task.burst("resume", "t", steps=[PAUSE])
    assert "Do this before anything else" in task.prompt()


def test_markers_committed_as_if_resolved_are_refused_once(task):
    task.start(shell("echo hi > README.md"), PAUSE)
    task.land("README.md", "bonjour\n")
    result = task.burst("resume", "t", steps=[shell("git merge origin/main; git commit -qam merged"), FINISH, FINISH])
    assert "still have conflict markers" in task.answer(2) and "- README.md" in task.answer(2)
    assert result["state"] == "pushed_no_pr"  # said once: a file may hold such lines on purpose


def test_a_merge_resolved_with_the_branchs_own_files_is_committed_too(task):
    """It changes no file, so the tree looks clean: left uncommitted, the PR would conflict for ever."""
    task.start(shell("echo hi > README.md"), PAUSE)
    task.land("README.md", "bonjour\n")
    task.burst("resume", "t", steps=[
        shell("git merge origin/main; git checkout --ours README.md; git add README.md"), FINISH])
    assert task.pushed("README.md") == "hi" and task.mergeable()


def test_turned_off_the_base_is_left_alone(task, monkeypatch):
    monkeypatch.setenv("HARNESS_MERGE_BASE", "false")
    task.start(shell("echo hi > README.md"), PAUSE)
    task.land("README.md", "bonjour\n")
    assert task.burst("resume", "t", steps=[FINISH])["state"] == "pushed_no_pr"
    assert "anything else" not in task.prompt() and not task.mergeable()


def test_work_a_kept_checkout_has_uncommitted_is_not_merged_over(task):
    task.start(shell("echo hi > greet.txt"), PAUSE)
    (task.work / "README.md").write_text("half done\n")
    task.land("notes.txt", "x\n")
    task.burst("resume", "t", steps=[shell("cat README.md; ls"), FINISH])
    assert "half done" in task.answer(1) and "notes.txt" not in task.answer(1)
    assert task.mergeable() and task.pushed("README.md") == "half done"  # merged at the finish instead


def test_a_base_that_cannot_be_fetched_holds_nothing_up(task):
    task.start(shell("echo hi > greet.txt"), PAUSE)
    found = git.merge_in(LocalTarget(repo=str(task.work)), "no-such-branch", remote="origin")
    assert found.status == "failed" and "no-such-branch" in found.why
    assert git.behind(LocalTarget(repo=str(task.work)), "no-such-branch", remote="origin") is False


def test_the_harness_merges_are_not_the_branchs_work(task, monkeypatch):
    """A PR's review since the last work is read from last_work: a merge of the base must not hide it."""
    task.start(shell("echo hi > greet.txt"), PAUSE)
    target = LocalTarget(repo=str(task.work))
    worked = sh(task.work, "log", "-1", "--format=%cI")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2040-01-01T00:00:00Z")
    task.land("notes.txt", "x\n")
    assert git.merge_in(target, "main", remote="origin").status == "merged"
    assert sh(task.work, "log", "-1", "--format=%cI").startswith("2040") and git.last_work(target) == worked


def test_a_burst_that_did_nothing_but_the_harness_merge_keeps_no_sandbox(task):
    task.start(shell("echo hi > greet.txt"), PAUSE)
    task.land("notes.txt", "x\n")

    class Owned(LocalTarget):
        owned = True

        def release(self):
            return "Released."

    ctx = HarnessContext(target=Owned(repo=str(task.work)), cfg=HarnessConfig(), slug="t", branch="harness/t",
                         state_key="k")
    assert base_branch.at_start(ctx) == "merged"
    cli._close(ctx)
    assert not ctx.kept
    sh(task.work, "commit", "-q", "--allow-empty", "-m", "work")
    cli._close(ctx)
    assert ctx.kept


def test_a_prs_conflict_is_fixed_alone_and_without_a_model_when_nothing_conflicts(task, monkeypatch):
    task.start(shell("echo hi > README.md"), PAUSE)
    monkeypatch.setattr(git, "repo_slug", lambda remote: "github.com/me/proj")
    monkeypatch.setattr(git, "find_pr", lambda repo, head, cfg=None: PR)
    monkeypatch.setattr(git, "feedback", lambda pr, cfg=None, since="": [])
    monkeypatch.setattr(git, "open_pr", lambda **kw: PR)
    monkeypatch.setenv("HARNESS_MERGE_BASE", "false")  # asked for by name, so done all the same
    task.land("notes.txt", "x\n")
    result = task.burst("run", "t", "--fix-conflict")
    assert (result["state"], result["pr"], result["said"]) == ("pr", PR, {"conflict": "none"})
    assert not task.requests and task.mergeable()

    task.land("README.md", "bonjour\n")
    result = task.burst("run", "t", "--task", "Greet.", "--fix-conflict", steps=[shell(RESOLVE), FINISH])
    assert "This burst is only for that" in task.prompt() and "- README.md" in task.prompt()
    assert (result["state"], result["pr"], result["said"]) == ("pr", PR, None) and task.mergeable()


def test_there_is_no_conflict_to_fix_on_a_branch_that_does_not_exist(task):
    with pytest.raises(SystemExit, match="does not exist"):
        cli.main(["--repo", str(task.work), "run", "new", "--task", "x", "--fix-conflict"])
