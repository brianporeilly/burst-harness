"""A review of an open PR, asked for from the orchestrator (`harness review`, review.of_pr): a reviewer with a fresh
context, read-only on the PR's branch. It ends with a verdict, posted as a review by the forge's reviewer (who can
approve or request changes), or as a comment when there is no reviewer token. Nothing is committed or pushed."""

import json

import pytest

from harness import cli, forge, git, review

from .conftest import git as sh_git
from .test_agents import llama  # noqa: F401 -- the fixture
from .test_claude_code import fake_claude  # noqa: F401 -- the fixture

PR = "https://github.com/o/r/pull/7"


def _result(out):
    return json.loads(out.split("HARNESS_RESULT ", 1)[1].splitlines()[0])


@pytest.fixture
def pushed(tmp_path, origin):
    """origin with the task's branch on it, a change of its own: the PR's."""
    work = tmp_path / "author"
    sh_git(tmp_path, "clone", "-q", str(origin), str(work))
    sh_git(work, "checkout", "-q", "-b", "harness/t1")
    (work / "f.py").write_text("def f():\n    return 1\n")
    sh_git(work, "add", "f.py")
    sh_git(work, "-c", "user.name=a", "-c", "user.email=a@example.com", "commit", "-q", "-m", "add f")
    sh_git(work, "push", "-q", "origin", "harness/t1")
    return sh_git(origin, "rev-parse", "harness/t1").strip()


@pytest.fixture(autouse=True)
def earlier(monkeypatch):
    """What was said on the PR before the review: nothing, unless a test says; never the real forge."""
    said = []
    monkeypatch.setattr(git, "feedback", lambda url, cfg=None, since="": list(said))
    return said


@pytest.fixture
def comments(monkeypatch):
    posted = []
    monkeypatch.setattr(git, "review_pr", lambda url, verdict, body, cfg=None: None)  # no reviewer token

    def comment(url, body, cfg=None):
        posted.append((url, body))
        return f"{url}#issuecomment-1"

    monkeypatch.setattr(git, "comment_pr", comment)
    return posted


def test_claude_code_reviews_the_pr_and_its_findings_are_commented(tmp_path, origin, pushed, comments, fake_claude,  # noqa: F811
                                                                    monkeypatch, capsys):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "review")
    monkeypatch.setenv("FAKE_CLAUDE_REPLY", "1. f.py:2 returns 1; the task asks for 2.")
    code = cli.main(["--repo-url", str(origin), "--repo", str(tmp_path / "w"), "--engine", "claude-code",
                     "--model", "claude-sonnet-5-5", "review", "t1", "--pr", PR])
    result = _result(capsys.readouterr().out)
    assert code == cli.EXIT_DONE and result["state"] == "reviewed"
    assert result["said"] == {"review": "1. f.py:2 returns 1; the task asks for 2.", "verdict": "comment",
                              "by": "Claude Code (claude-sonnet-5-5)", "comment": f"{PR}#issuecomment-1"}
    [(url, body)] = comments
    assert url == PR and body.startswith("**Review by Claude Code (claude-sonnet-5-5)**, asked for from the "
                                         "orchestrator") and body.endswith("the task asks for 2.")
    [argv] = fake_claude()
    prompt = argv[argv.index("-p") + 1]
    assert prompt.startswith(f"Review pull request {PR}: the change on this branch, against origin/main.")
    assert "return 1" in prompt  # the PR's diff, from its branch
    assert argv[argv.index("--append-system-prompt") + 1] == review.PR_SYSTEM  # not a task's rules
    assert argv[argv.index("--model") + 1] == "claude-sonnet-5-5" and "--max-turns" in argv
    assert sh_git(origin, "rev-parse", "harness/t1").strip() == pushed  # nothing pushed, whatever it wrote


def _commit_rules(tmp_path, origin, branch, text, name="rules"):
    work = tmp_path / name
    sh_git(tmp_path, "clone", "-q", str(origin), str(work))
    sh_git(work, "checkout", "-q", branch)
    (work / ".harness").mkdir(exist_ok=True)
    (work / review.RULES_FILE).write_text(text)
    sh_git(work, "add", "-f", ".harness")
    sh_git(work, "-c", "user.name=a", "-c", "user.email=a@example.com", "commit", "-qm", "review rules")
    sh_git(work, "push", "-q", "origin", branch)


def test_the_repos_rules_say_what_is_blocking_from_the_base_branch_alone(tmp_path, origin, pushed, comments,
                                                                         fake_claude, earlier, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "review")
    monkeypatch.setenv("FAKE_CLAUDE_REPLY", "1. **nit** f.py:2\n\nVERDICT: APPROVE")
    earlier.append({"who": "reviewer", "when": "then", "text": "f returns 1: blocking."})
    argv = ["--repo-url", str(origin), "--repo", str(tmp_path / "w"), "--engine", "claude-code", "review", "t1",
            "--pr", PR]

    # On the PR's branch only: a change doesn't choose what it is judged by.
    _commit_rules(tmp_path, origin, "harness/t1", "Nothing is blocking.", "theirs")
    cli.main(argv)
    assert "rules" not in _result(capsys.readouterr().out)["said"]
    first = fake_claude()[-1]
    assert first[first.index("--append-system-prompt") + 1] == review.PR_SYSTEM

    # On the base branch, put there after the checkout was made: read fresh.
    _commit_rules(tmp_path, origin, "main", "Only {crashes} are blocking.\n", "ours")
    cli.main(argv)
    said = _result(capsys.readouterr().out)["said"]
    assert said["rules"] == review.rules_label("Only {crashes} are blocking.") and said["verdict"] == "approve"
    last = fake_claude()[-1]
    system = last[last.index("--append-system-prompt") + 1]
    assert "Only {crashes} are blocking." in system and "Nothing is blocking." not in system
    assert "has a bug" not in system  # the harness's own definition is gone, and nothing else is
    assert "You are read-only" in system and "**still blocking**" in system and "VERDICT: REQUEST_CHANGES" in system
    assert "f returns 1: blocking." in last[last.index("-p") + 1]


def test_rules_that_cannot_be_given_whole_stop_the_review(tmp_path, origin, pushed, comments):
    argv = ["--repo-url", str(origin), "--repo", str(tmp_path / "w"), "--engine", "claude-code", "review", "t1",
            "--pr", PR]
    _commit_rules(tmp_path, origin, "main", "x" * (review.RULES_CHARS + 1))
    with pytest.raises(SystemExit, match="more than 20000: nothing was reviewed"):
        cli.main(argv)
    with pytest.raises(SystemExit, match="Could not read .*nothing was reviewed"):
        cli.main(["--base-branch", "gone", *argv])
    work = tmp_path / "rules"
    (work / review.RULES_FILE).unlink()
    (work / review.RULES_FILE).symlink_to("/etc/passwd")
    sh_git(work, "add", "-f", ".harness")
    sh_git(work, "-c", "user.name=a", "-c", "user.email=a@example.com", "commit", "-qm", "a link")
    sh_git(work, "push", "-q", "origin", "main")
    with pytest.raises(SystemExit, match="not a plain file"):
        cli.main(argv)
    assert comments == []


def test_a_replay_goes_by_the_rules_of_its_base_unless_it_has_instructions(tmp_path, origin, pushed, fake_claude,  # noqa: F811
                                                                           monkeypatch, capsys):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "review")
    monkeypatch.setenv("FAKE_CLAUDE_REPLY", "NO FINDINGS")
    before = sh_git(origin, "rev-parse", "main").strip()
    _commit_rules(tmp_path, origin, "main", "Only crashes are blocking.")
    after = sh_git(origin, "rev-parse", "main").strip()

    def replay(base, *more):
        cli.main(["--repo-url", str(origin), "--repo", str(tmp_path / "w"), "--engine", "claude-code", "review",
                  "t1", "--replay", "--base", base, "--head", pushed, *more])
        return _result(capsys.readouterr().out)["said"].get("rules")

    assert replay(before) is None  # the repo had none then
    assert replay(after) == review.rules_label("Only crashes are blocking.")
    assert replay(after, "--instructions=Score it.") is None
    assert "Only crashes" not in " ".join(fake_claude()[-1])


def test_a_profile_reviews_the_pr_read_only(tmp_path, origin, pushed, comments, llama, capsys):  # noqa: F811
    reviewer, requests = llama([{"text": "NO FINDINGS"}])
    scenario = tmp_path / "scenario.toml"
    scenario.write_text(f'[agents.reviewer]\nprovider = "llamacpp"\nbase_url = "{reviewer}"\nmodel_id = "r"\n'
                        'use_for = "reviewing"\n')
    cli.main(["--config", str(scenario), "--repo-url", str(origin), "--repo", str(tmp_path / "w"),
              "review", "t1", "--pr", PR, "--by", "reviewer"])
    result = _result(capsys.readouterr().out)
    assert result["state"] == "reviewed" and result["said"]["by"] == "reviewer"
    assert "Review pull request" in json.dumps(requests[0]["messages"])
    assert comments[0][1].endswith("No findings: nothing worth changing.\n\n**Verdict:** approve.")
    assert result["said"]["verdict"] == "approve"
    assert "VERDICT: REQUEST_CHANGES" in json.dumps(requests[0]["messages"])  # a profile is told the rules too


def test_a_profile_review_that_fails_posts_nothing(tmp_path, origin, pushed, comments, monkeypatch, capsys):
    """A reviewer out of credit had its error posted on the PR as its review."""
    from .test_agents import DEAD

    # What the delegate tool reports for a model call that raised (agent.delegate_function).
    monkeypatch.setattr(review, "run", lambda ctx, name, brief="": f"{name} failed: EventLoopException: no credit")
    scenario = tmp_path / "scenario.toml"
    scenario.write_text(f'[agents.reviewer]\nprovider = "llamacpp"\nbase_url = "{DEAD}"\nmodel_id = "r"\n'
                        'use_for = "reviewing"\n')
    with pytest.raises(SystemExit, match="The review failed, and nothing was posted: reviewer failed:"):
        cli.main(["--config", str(scenario), "--repo-url", str(origin), "--repo", str(tmp_path / "w"),
                  "review", "t1", "--pr", PR, "--by", "reviewer"])
    assert not comments  # nothing posted, as a review or a comment
    assert _result(capsys.readouterr().out)["state"] == "error"  # the orchestrator's review failed: the loop stops


def test_a_comment_that_cant_be_posted_is_said_and_the_findings_kept(tmp_path, origin, pushed, fake_claude,  # noqa: F811
                                                                      monkeypatch, capsys):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "review")
    monkeypatch.setenv("FAKE_CLAUDE_REPLY", "A finding.")

    def refused(url, body, cfg=None):
        raise git.GitError("gh api failed: HTTP 403")

    monkeypatch.setattr(git, "comment_pr", refused)
    monkeypatch.setattr(git, "review_pr", lambda url, verdict, body, cfg=None: None)
    cli.main(["--repo-url", str(origin), "--repo", str(tmp_path / "w"), "--engine", "claude-code",
              "review", "t1", "--pr", PR])
    result = _result(capsys.readouterr().out)
    assert result["state"] == "reviewed" and result["said"]["review"] == "A finding."
    assert result["said"]["reason"] == "the comment could not be posted: gh api failed: HTTP 403"


def test_no_branch_no_review_and_strands_needs_a_profile(tmp_path, origin, pushed, comments):
    with pytest.raises(SystemExit, match="harness/gone is not on origin"):
        cli.main(["--repo-url", str(origin), "--repo", str(tmp_path / "a"), "--engine", "claude-code",
                  "review", "t1", "--pr", PR, "--branch", "harness/gone"])
    with pytest.raises(SystemExit, match="A review needs a profile"):
        cli.main(["--repo-url", str(origin), "--repo", str(tmp_path / "b"), "review", "t1", "--pr", PR])
    assert comments == []


def test_comments_go_to_the_prs_forge(monkeypatch):
    said = []
    monkeypatch.setattr(git, "_gh", lambda args, what, as_token="": said.append(args) or "https://github.com/o/r/pull/7#c\n")
    assert git.comment_pr(PR, "**Review**") == "https://github.com/o/r/pull/7#c"
    assert said == [["api", "repos/o/r/issues/7/comments", "-f", "body=**Review**", "--jq", ".html_url"]]

    from harness.config import HarnessConfig

    cfg = HarnessConfig(forges=("forgejo=https://forgejo.example.com",))
    asked = []
    monkeypatch.setattr(forge, "_api", lambda host, method, path, body=None, token=None: asked.append((method, path, body))
                        or (201, {"html_url": "https://forgejo.example.com/o/r/pulls/3#issuecomment-9"}))
    url = git.comment_pr("https://forgejo.example.com/o/r/pulls/3", "**Review**", cfg)
    assert url.endswith("#issuecomment-9")
    assert asked == [("POST", "/repos/o/r/issues/3/comments", {"body": "**Review**"})]


def test_the_verdict_is_read_from_the_reviews_last_line():
    assert review.verdict("1. **blocking** f.py:2 returns 1.\n\nVERDICT: REQUEST_CHANGES") == (
        "request_changes", "1. **blocking** f.py:2 returns 1.")
    assert review.verdict("1. **nit** a name.\n**VERDICT: APPROVE**\n") == ("approve", "1. **nit** a name.")
    assert review.verdict("A finding.\n`Verdict: request changes.`")[0] == "request_changes"
    assert review.verdict("NO FINDINGS") == ("approve", "No findings: nothing worth changing.")
    assert review.verdict("VERDICT: APPROVE, but see above.\nMore text.") == (
        "comment", "VERDICT: APPROVE, but see above.\nMore text.")  # only a last line of its own counts
    assert review.verdict("A finding.") == ("comment", "A finding.")


def test_the_review_is_posted_as_the_reviewer_with_its_verdict(tmp_path, origin, pushed, fake_claude,  # noqa: F811
                                                               monkeypatch, capsys, earlier):
    earlier += [{"who": "review-bot", "when": "2026-11-25T10:00:00Z", "where": "review (request_changes)",
                 "text": "1. **blocking** f.py:2 returns 1."},
                {"who": "coding-bot", "when": "2026-11-25T11:00:00Z", "where": "", "text": "Declined: the plan says 1."}]
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "review")
    monkeypatch.setenv("FAKE_CLAUDE_REPLY", "The earlier point was answered.\n\nVERDICT: APPROVE")
    reviewed, commented = [], []
    monkeypatch.setattr(git, "review_pr", lambda url, verdict, body, cfg=None: reviewed.append((url, verdict, body))
                        or f"{url}#issuecomment-5")
    monkeypatch.setattr(git, "comment_pr", lambda url, body, cfg=None: commented.append(body) or url)
    cli.main(["--repo-url", str(origin), "--repo", str(tmp_path / "w"), "--engine", "claude-code",
              "review", "t1", "--pr", PR])
    result = _result(capsys.readouterr().out)
    assert {k: v for k, v in result["said"].items() if k != "by"} == {
        "review": "The earlier point was answered.", "verdict": "approve", "posted": f"{PR}#issuecomment-5"}
    [(url, verdict, body)] = reviewed
    assert url == PR and verdict == "approve" and body.endswith("answered.\n\n**Verdict:** approve.")
    assert commented == []
    [argv] = fake_claude()
    prompt = argv[argv.index("-p") + 1]
    assert "Earlier on this PR, oldest first" in prompt
    assert prompt.index("review-bot on review (request_changes)") < prompt.index("coding-bot (2026-11-25T11:00:00Z)")


def test_a_review_the_forge_refuses_becomes_a_comment(tmp_path, origin, pushed, fake_claude, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "review")
    monkeypatch.setenv("FAKE_CLAUDE_REPLY", "1. **blocking** a bug.\nVERDICT: REQUEST_CHANGES")

    def refused(url, verdict, body, cfg=None):
        raise git.GitError("forgejo refused the review (422): approve your own pull is not allowed")

    commented = []
    monkeypatch.setattr(git, "review_pr", refused)
    monkeypatch.setattr(git, "comment_pr", lambda url, body, cfg=None: commented.append(body) or url + "#c")
    cli.main(["--repo-url", str(origin), "--repo", str(tmp_path / "w"), "--engine", "claude-code",
              "review", "t1", "--pr", PR])
    captured = capsys.readouterr()
    result = _result(captured.out)
    assert result["said"]["verdict"] == "request_changes" and result["said"]["comment"] == PR + "#c"
    assert commented[0].endswith("**Verdict:** changes requested.")
    assert "Could not post the review as the reviewer" in captured.err


def test_reviews_go_to_the_prs_forge_as_its_reviewer(monkeypatch):
    from harness.config import HarnessConfig

    cfg = HarnessConfig(forges=("forgejo=https://forgejo.example.com",))
    fpr = "https://forgejo.example.com/o/r/pulls/3"
    asked = []
    monkeypatch.setattr(forge, "_api", lambda host, method, path, body=None, token=None:
                        asked.append((method, path, body, token)) or (200, {"html_url": fpr + "#issuecomment-4"}))
    monkeypatch.delenv("FORGEJO_REVIEWER_TOKEN", raising=False)
    monkeypatch.setenv("FORGEJO_TOKEN", "author-secret")
    assert git.review_pr(fpr, "approve", "Fine.", cfg) is None and asked == []  # no reviewer: none posted

    monkeypatch.setenv("FORGEJO_REVIEWER_TOKEN", "reviewer-secret")
    assert git.review_pr(fpr, "request_changes", "A bug.", cfg) == fpr + "#issuecomment-4"
    assert asked == [("POST", "/repos/o/r/pulls/3/reviews", {"event": "REQUEST_CHANGES", "body": "A bug."},
                      "reviewer-secret")]
    assert "reviewer-secret" in forge.all_tokens(cfg) and "author-secret" in forge.all_tokens(cfg)

    said = []
    monkeypatch.setattr(git, "_gh", lambda args, what, as_token="": said.append((args, as_token)) or PR + "#r\n")
    monkeypatch.setenv("GITHUB_REVIEWER_TOKEN", "gh-reviewer")
    assert git.review_pr(PR, "approve", "Fine.", cfg) == PR + "#r"
    assert said == [(["api", "repos/o/r/pulls/7/reviews", "-f", "event=APPROVE", "-f", "body=Fine.",
                      "--jq", ".html_url"], "gh-reviewer")]


def test_a_replay_reviews_a_merged_change_as_it_stood_and_posts_nothing(tmp_path, origin, pushed, fake_claude,  # noqa: F811
                                                                         earlier, monkeypatch, capsys):
    """For comparing reviewers: the PR's head when it was reviewed, against its base then, after the PR was merged,
    its branch deleted and main moved on. The same brief, without what was said on the PR (the review being
    replayed among it), and nothing posted."""
    base = sh_git(origin, "rev-parse", "main").strip()
    work = tmp_path / "later"
    sh_git(tmp_path, "clone", "-q", str(origin), str(work))
    sh_git(work, "checkout", "-q", "harness/t1")
    (work / "f.py").write_text("def f():\n    return 2\n")  # the fix the review asked for
    sh_git(work, "-c", "user.name=a", "-c", "user.email=a@example.com", "commit", "-qam", "fix f")
    sh_git(work, "push", "-q", "origin", "harness/t1")
    sh_git(origin, "update-ref", "refs/pull/7/head", "harness/t1")  # as a forge keeps a PR's head
    sh_git(origin, "update-ref", "refs/heads/main", "harness/t1")  # merged
    sh_git(origin, "branch", "-q", "-D", "harness/t1")  # and its branch deleted
    earlier.append({"who": "reviewer", "when": "then", "text": "f returns 1, not 2: blocking."})

    def no_posting(*args, **kwargs):
        raise AssertionError("a replay posts nothing")

    monkeypatch.setattr(git, "review_pr", no_posting)
    monkeypatch.setattr(git, "comment_pr", no_posting)
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "review")
    monkeypatch.setenv("FAKE_CLAUDE_REPLY", "1. f.py:2 returns 1; the task asks for 2.\n\nVERDICT: REQUEST_CHANGES")
    code = cli.main(["--repo-url", str(origin), "--repo", str(tmp_path / "w"), "--engine", "claude-code",
                     "--model", "claude-sonnet-5-5", "review", "t1", "--replay", "--base", base[:10],
                     "--head", pushed, "--pr", PR])
    out = capsys.readouterr().out
    result = _result(out)
    assert code == cli.EXIT_DONE and result["state"] == "reviewed"
    assert result["said"] == {"review": "1. f.py:2 returns 1; the task asks for 2.", "verdict": "request_changes",
                              "by": "Claude Code (claude-sonnet-5-5)",
                              "replay": {"base": base, "head": pushed, "pr": PR}}
    assert "nothing was posted" in out
    [argv] = fake_claude()
    prompt = argv[argv.index("-p") + 1]
    assert prompt.startswith(f"Review pull request {PR}: the change on this branch, against origin/main.")
    assert "return 1" in prompt and "return 2" not in prompt  # the change as it stood, against its base then
    assert "blocking" not in prompt.split("<earlier>")[0] and "<earlier>" not in prompt  # nothing said on the PR
    assert sh_git(origin, "rev-parse", "main").strip() != base  # origin as it was: only this clone's ref moved


def test_a_replays_reviewer_cannot_see_what_came_after(tmp_path, origin, pushed, fake_claude, monkeypatch, capsys):  # noqa: F811
    """Reviewers read the fix they were being tested on, from the PR's own head (origin/pull/1) in their clone."""
    base = sh_git(origin, "rev-parse", "main").strip()
    work = tmp_path / "later"
    sh_git(tmp_path, "clone", "-q", str(origin), str(work))
    sh_git(work, "checkout", "-q", "harness/t1")
    (work / "f.py").write_text("def f():\n    return 2\n")
    sh_git(work, "-c", "user.name=a", "-c", "user.email=a@example.com", "commit", "-qam", "fix f")
    fix = sh_git(work, "rev-parse", "HEAD").strip()
    sh_git(work, "tag", "v1")
    sh_git(work, "push", "-q", "origin", "harness/t1", "v1", "HEAD:refs/heads/main", "HEAD:refs/pull/7/head",
           "HEAD:refs/heads/harness/other")
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "review")
    monkeypatch.setenv("FAKE_CLAUDE_REPLY", "NO FINDINGS")
    argv = ["--repo-url", str(origin), "--repo", str(tmp_path / "w"), "--engine", "claude-code", "review", "t1",
            "--replay", "--base", base, "--head", pushed]
    clone = tmp_path / "w"
    assert cli.main(argv) == cli.EXIT_DONE
    assert "already there" not in capsys.readouterr().err
    assert sh_git(clone, "for-each-ref", "--format=%(refname) %(objectname)").strip() == \
        f"refs/remotes/origin/main {base}"
    assert sh_git(clone, "rev-parse", "HEAD").strip() == pushed
    assert fix not in sh_git(clone, "log", "--all", "--reflog", "--format=%H")
    assert not (clone / ".git" / "FETCH_HEAD").exists()

    # A checkout that was there before may hold someone's work: left as it is, and said.
    sh_git(clone, "branch", "mine", pushed)
    assert cli.main(argv) == cli.EXIT_DONE
    assert "was already there, so its other branches are left" in capsys.readouterr().err
    assert sh_git(clone, "branch", "--list", "mine").strip() == "mine"


def test_a_replay_needs_its_commits(tmp_path, origin, pushed, comments, capsys):
    with pytest.raises(SystemExit, match="--replay needs --base"):
        cli.main(["--repo-url", str(origin), "--repo", str(tmp_path / "w"), "review", "t1", "--replay",
                  "--head", pushed])
    with pytest.raises(SystemExit, match="needs --pr"):
        cli.main(["--repo-url", str(origin), "--repo", str(tmp_path / "w"), "review", "t1"])
    with pytest.raises(SystemExit, match="The head commit 1234567 is not in origin"):
        cli.main(["--repo-url", str(origin), "--repo", str(tmp_path / "w"), "--engine", "claude-code",
                  "review", "t1", "--replay", "--base", pushed, "--head", "1234567"])
    assert comments == []


def test_a_replay_can_have_its_own_instructions_leave_paths_out_and_take_longer(tmp_path, origin, pushed,
                                                                                fake_claude, monkeypatch, capsys):  # noqa: F811
    """A review of a whole repo, scored to a form of its own: its instructions in place of the harness's (findings,
    then a verdict), vendored paths left out of the brief's diff, limits of its own, and all of its reply kept."""
    base = sh_git(origin, "rev-parse", "main").strip()
    work = tmp_path / "later"
    sh_git(tmp_path, "clone", "-q", str(origin), str(work))
    sh_git(work, "checkout", "-q", "harness/t1")
    (work / "docs" / "vendor").mkdir(parents=True)
    (work / "docs" / "vendor" / "api.md").write_text("VENDORED TEXT\n")
    (work / "Cargo.lock").write_text("LOCKED\n")
    sh_git(work, "add", ".")
    sh_git(work, "-c", "user.name=a", "-c", "user.email=a@example.com", "commit", "-qm", "vendor")
    sh_git(work, "push", "-q", "origin", "harness/t1")
    head = sh_git(origin, "rev-parse", "harness/t1").strip()
    report = "| criterion | score |\n" + "| x | 4 |\n" * 400  # longer than other said texts may be
    monkeypatch.setattr(git, "review_pr", lambda *a, **k: pytest.fail("a replay posts nothing"))
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "review")
    monkeypatch.setenv("FAKE_CLAUDE_REPLY", report)
    code = cli.main(["--repo-url", str(origin), "--repo", str(tmp_path / "w"), "--engine", "claude-code",
                     "review", "t1", "--replay", "--base", base, "--head", head,
                     "--instructions=Score it 1 to 5 on {ten} criteria, in a table.",
                     "--exclude=Cargo.lock", "--exclude=docs/vendor/", "--max-minutes=60", "--max-calls=150"])
    out = capsys.readouterr().out
    result = _result(out)
    assert code == cli.EXIT_DONE and result["said"]["review"] == report.strip()  # all of it, no verdict
    assert result["said"]["verdict"] == "comment"
    [argv] = fake_claude()
    prompt = argv[argv.index("-p") + 1]
    asked = prompt.split("<instructions>")[1].split("</instructions>")[0]
    assert asked.strip() == "Score it 1 to 5 on {ten} criteria, in a table."
    assert "at most ten" not in prompt and "VERDICT" not in " ".join(argv)  # the harness's own form is gone
    assert "return 1" in prompt and "VENDORED" not in prompt and "LOCKED" not in prompt
    assert "Left out of this list and the diff, though you can read them: Cargo.lock, docs/vendor/." in prompt
    assert "at most 60 minutes, 150 model calls" in out


def test_a_prs_review_keeps_the_harness_brief(tmp_path, origin, pushed, comments):
    with pytest.raises(SystemExit, match="for a --replay"):
        cli.main(["--repo-url", str(origin), "--repo", str(tmp_path / "w"), "review", "t1", "--pr", PR,
                  "--instructions", "Score it."])
    with pytest.raises(SystemExit, match="--max-calls is at least 1"):
        cli.main(["--repo-url", str(origin), "--repo", str(tmp_path / "w"), "review", "t1", "--pr", PR,
                  "--max-calls", "0"])


def test_claude_codes_review_runs_at_the_effort_asked_for_and_says_so(tmp_path, origin, pushed, comments,  # noqa: F811
                                                                      fake_claude, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "review")
    monkeypatch.setenv("FAKE_CLAUDE_REPLY", "NO FINDINGS")
    code = cli.main(["--repo-url", str(origin), "--repo", str(tmp_path / "w"), "--engine", "claude-code",
                     "--model", "claude-sonnet-5-5", "--effort", "high", "review", "t1", "--pr", PR])
    result = _result(capsys.readouterr().out)
    assert code == cli.EXIT_DONE and result["said"]["by"] == "Claude Code (claude-sonnet-5-5, effort high)"
    [argv] = fake_claude()
    assert argv[argv.index("--effort") + 1] == "high"
