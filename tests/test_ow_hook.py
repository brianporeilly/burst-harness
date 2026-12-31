"""ow_hook and shell_timeout: outwait's `ow suggest` on the agent's shell commands (ow_policy.py, ow_hook.py), with a
fake `ow` standing in for outwait."""

import json
import re
import os
import shlex
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest

from harness import cli, ow_hook, ow_policy
from harness.config import HarnessConfig

from . import fake_llama
from .conftest import git
from .test_agents import llama  # noqa: F401 -- the fixture
from .test_target_endpoint import FakeTarget

FILTERED = "cargo test 2>&1 | tail -5"
LOOP = "until grep -q done x.log; do sleep 5; done"
REFUSE = {"code": "filtered_command", "why": "The pipe hides cargo's exit code.",
          "use": "run `ow run --name test --wait --timeout 100s -- cargo test`", "refuse": True}
ADVISE_ONLY = {"code": "sleep_then_check", "why": "A fixed sleep.", "use": "`ow wait`", "refuse": False}

# `ow suggest --json`: the filtered build refused, with a `line` unless it says NOLINE; a sleep only advised. `ow ls`:
# the jobs in $FAKE_OW_JOBS.
# `ow kill`: noted in $FAKE_OW_LOG. Anything else (ow run, ow wait): prints its arguments.
FAKE_OW = r'''#!PYTHON
import json, os, sys
args = sys.argv[1:]
if os.environ.get("FAKE_OW_LOG"):
    with open(os.environ["FAKE_OW_LOG"], "a") as log:
        log.write(json.dumps(args) + "\n")
if args[:2] == ["suggest", "--json"]:
    line = args[-1]
    found = []
    if "| tail" in line:
        found.append(REFUSE)
    if line.startswith("sleep"):
        found.append(ADVISE_ONLY)
    out = {"suggestions": found}
    if found and "| tail" in line and "NOLINE" not in line:
        out["line"] = "echo ran-by-ow"
    print(json.dumps(out))
    sys.exit(1 if found else 0)
if args == ["--version"]:
    print("outwait", os.environ.get("FAKE_OW_VERSION", "0.7.0"))
    sys.exit(0)
if args[:1] == ["ls"]:
    print(json.dumps({"v": 1, "jobs": json.loads(os.environ.get("FAKE_OW_JOBS", "[]")), "more": 0}))
    sys.exit(0)
print("ow", *args)
'''.replace("REFUSE", repr(REFUSE)).replace("ADVISE_ONLY", repr(ADVISE_ONLY))


@pytest.fixture
def fake_ow(tmp_path, monkeypatch):
    bin_dir = tmp_path / "ow-bin"
    bin_dir.mkdir()
    script = bin_dir / "ow"
    script.write_text(FAKE_OW.replace("PYTHON", sys.executable))
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "ow.log"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_OW_LOG", str(log))
    return lambda: [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


# --- the policy ---------------------------------------------------------------------------------------------------


def test_refuse_refuses_only_what_ow_can_replace_and_lets_the_third_try_through():
    record = ow_policy.Record("refuse")
    assert record.decide("sleep 30; tail x.log", [ADVISE_ONLY]) == ("", "")  # nothing ow can do exactly
    action, text = record.decide(FILTERED, [REFUSE])
    assert action == "refused" and text.startswith("Not run. The pipe hides") and "ow run --name test" in text
    assert record.decide(FILTERED, [REFUSE])[0] == "refused"
    assert record.decide(FILTERED, [REFUSE]) == ("overrode", "")  # the third time: let through, and noted
    assert record.decide("make test | tail", [REFUSE])[0] == "refused"  # another line is counted afresh


def test_advise_advises_on_everything_ow_flags_and_off_and_prompt_do_nothing():
    record = ow_policy.Record("advise")
    action, text = record.decide("sleep 30; tail x.log", [ADVISE_ONLY])
    assert action == "advised" and text == "[harness] outwait: A fixed sleep. Instead: `ow wait`"
    for mode in ("off", "prompt"):
        assert ow_policy.Record(mode).decide(FILTERED, [REFUSE]) == ("", "")


def test_run_runs_owns_line_and_refuses_what_it_has_no_line_for():
    record = ow_policy.Record("run")
    assert record.decide(FILTERED, [REFUSE], "{ ow run; }") == ("rewritten", "{ ow run; }")
    assert record.decide("sleep 30; tail x.log", [ADVISE_ONLY], "") == ("", "")
    assert record.decide("if make | grep x; then :; fi", [REFUSE], "")[0] == "refused"  # no line: as in refuse
    record.decide("if make | grep x; then :; fi", [REFUSE], "")
    assert record.decide("if make | grep x; then :; fi", [REFUSE], "")[0] == "overrode"
    numbers = record.numbers()
    assert (numbers["rewritten"], numbers["refused"], numbers["overrode"], numbers["no_line"]) == (1, 2, 1, 2)
    assert ow_policy.line_timeout("{ ow run --name a -- make; ow wait a --timeout 100s; }") == 160
    assert ow_policy.line_timeout("ow wait a --timeout 100s; ow wait b --timeout 100s") == 260  # one after another
    assert ow_policy.line_timeout("make") == 160  # at least one build's wait
    assert ow_policy.line_timeout("ow wait a --timeout none") == ow_policy.WAIT_MOST


def test_the_waits_in_a_line_are_added_up_by_their_own_timeouts():
    waits = ow_policy.waits
    chained = ("cd x && ow run --name full --wait --timeout 110s -- cargo test 2>&1; "
               "ow wait full --timeout 100s >/dev/null 2>&1; ow read full --max-bytes 0 | grep -E 'a|b'")
    assert waits(chained) == 210
    assert waits("ow run --name f --timeout 10m --wait -- cargo test | tail -3") == 600
    assert waits("ow wait f") == ow_policy.WAIT_DEFAULT == 540  # ow's own 9 minutes
    assert waits("ow wait f --timeout=90 && ow run --until ready --timeout 1.5m -- ./serve") == 180
    assert waits("if ow wait f --timeout 30s; then\n  ow wait g --timeout 500ms; fi") == 30.5
    assert waits("x=$(ow run --name f --quiet -- make) && ow wait \"$x\" --timeout 100s") == 100
    assert waits("ow wait f --timeout none") == float("inf")
    # Repeated, the last one counts, as ow takes it: an appended limit shortens the wait.
    assert waits("ow run --timeout none --name t --wait --timeout 100s -- make test") == 100
    assert waits("ow wait f --timeout=50s --timeout 300s") == 300
    # Waits for nothing: a run that doesn't wait, a wait in the background, ow in text, a line that can't be read.
    for line in ("ow run --name f -- make --timeout 900", "ow wait f --timeout 1h &", "echo ow wait f",
                 "grep 'ow wait' x", "cargo test", "echo 'unclosed"):
        assert waits(line) == 0, line


def test_waits_as_long_as_the_shell_call_are_advised_refused_or_given_the_time():
    line = "ow run --name f --wait --timeout 600s -- cargo test"
    over = ow_policy.over_timeout(line, 120)
    assert over is not None and over["code"] == "wait_over_timeout" and over["refuse"]
    assert "add up to 600s" in over["why"] and "after 120s" in over["why"]
    assert ow_policy.over_timeout(line, 900) is None
    assert ow_policy.over_timeout("ow wait f --timeout 120s", 120) is not None  # it ends with the call: too late
    assert ow_policy.over_timeout("ow wait f --timeout 100s", 120) is None

    advised = ow_policy.Record("advise").decide(line, [], over=over)
    assert advised[0] == "advised" and "after 120s" in advised[1]
    refusing = ow_policy.Record("refuse")
    action, reason = refusing.decide(line, [], over=over)
    assert action == "refused" and reason.startswith("Not run. ") and "less than 120s" in reason
    running = ow_policy.Record("run")
    assert running.decide(line, [], over=over) == ("lengthened", "")
    assert running.decide(FILTERED, [REFUSE], "{ ow run; }", over) == ("rewritten", "{ ow run; }")
    numbers = running.numbers()
    assert (numbers["lengthened"], numbers["rewritten"]) == (1, 1)
    assert numbers["decisions"][0]["code"] == "wait_over_timeout"
    for mode in ("off", "prompt"):
        assert ow_policy.Record(mode).decide(line, [], over=over) == ("", "")


def test_what_the_next_shell_call_did_after_a_decision_is_recorded():
    record = ow_policy.Record("refuse")
    assert record.before("ls") == ""  # nothing decided yet
    record.decide(FILTERED, [REFUSE])
    assert record.before("cd x && ow run --name test --wait --timeout 100s -- cargo test") == "ow"
    assert record.before("ls") == ""  # only the first call after a decision
    record.decide(FILTERED, [REFUSE])
    assert record.before(f"  {FILTERED} ") == "same"
    record.decide(FILTERED, [REFUSE])  # overrode
    assert record.before("cargo test > t.log 2>&1; tail -5 t.log") == "other"
    numbers = record.numbers()
    assert {k: numbers[k] for k in ("mode", "advised", "refused", "overrode")} == {
        "mode": "refuse", "advised": 0, "refused": 2, "overrode": 1}
    assert numbers["next"] == {"ow": 1, "same": 1, "other": 1}
    assert numbers["decisions"][0] == {"action": "refused", "code": "filtered_command", "command": FILTERED,
                                       "next": "ow"}
    assert ow_policy.next_kind("echo now; ow wait test", "x") == "ow"
    assert ow_policy.next_kind("cat flow wait", "x") == "other"  # not ow


def test_a_check_that_cannot_be_made_finds_nothing():
    assert ow_policy.suggestions(lambda shell: (127, ""), FILTERED) == ([], "")  # no ow
    assert ow_policy.suggestions(lambda shell: (0, ""), "ls") == ([], "")
    assert ow_policy.suggestions(lambda shell: (1, "not json"), FILTERED) == ([], "")
    asked = []
    found = ow_policy.suggestions(lambda shell: (asked.append(shell), (1, json.dumps({"suggestions": [REFUSE]})))[1],
                                  "echo 'a b'")
    assert found == ([REFUSE], "") and asked == ["ow suggest --json -- 'echo '\"'\"'a b'\"'\"''"]
    with_line = json.dumps({"suggestions": [REFUSE], "line": "{ ow run; }"})
    assert ow_policy.suggestions(lambda shell: (1, with_line), FILTERED) == ([REFUSE], "{ ow run; }")
    with pytest.raises(ValueError, match="ow_hook must be one of"):
        ow_policy.check_mode("block")


# --- Claude Code's hook: this file, run as a script ----------------------------------------------------------------


def _hook(log, mode, phase, command, tool="Bash"):
    return subprocess.run([sys.executable, ow_policy.__file__, "--mode", mode, "--phase", phase, "--log", str(log)],
                          input=json.dumps({"tool_name": tool, "tool_input": {"command": command}}),
                          capture_output=True, text=True)


def test_claude_codes_hook_refuses_before_and_records_what_followed(tmp_path, fake_ow):
    log = tmp_path / "ow-log.jsonl"
    refused = _hook(log, "refuse", "pre", FILTERED)
    assert refused.returncode == 2 and refused.stderr.startswith("Not run. The pipe hides")
    assert _hook(log, "refuse", "pre", "ow run --name test --wait --timeout 100s -- cargo test").returncode == 0
    assert _hook(log, "refuse", "pre", FILTERED).returncode == 2
    assert _hook(log, "refuse", "pre", FILTERED).returncode == 0  # the third time
    assert _hook(log, "refuse", "pre", "ls", tool="Edit").returncode == 0  # not a shell call: not noted
    numbers = ow_policy.Record.from_lines("refuse", log.read_text()).numbers()
    assert (numbers["refused"], numbers["overrode"]) == (2, 1)
    assert numbers["next"] == {"ow": 1, "same": 1, "other": 0}


def test_claude_codes_hook_advises_after_the_command(tmp_path, fake_ow):
    log = tmp_path / "ow-log.jsonl"
    assert _hook(log, "advise", "pre", FILTERED).stdout == ""  # before: only noted
    after = _hook(log, "advise", "post", FILTERED)
    assert after.returncode == 0
    assert json.loads(after.stdout) == {"hookSpecificOutput": {
        "hookEventName": "PostToolUse",
        "additionalContext": "[harness] outwait: The pipe hides cargo's exit code. Instead: "
                             "run `ow run --name test --wait --timeout 100s -- cargo test`"}}
    _hook(log, "advise", "pre", "cargo test")
    numbers = ow_policy.Record.from_lines("advise", log.read_text()).numbers()
    assert numbers["advised"] == 1 and numbers["next"]["other"] == 1


def test_claude_code_is_given_the_hook_and_the_timeout_in_its_settings():
    from harness.claude_code import ClaudeCodeEngine
    from harness.context import HarnessContext

    def engine(**settings):
        target = FakeTarget(repo="/workspace/repo")
        cfg = HarnessConfig(engine="claude-code", **settings)
        found = ClaudeCodeEngine(HarnessContext(target=target, cfg=cfg, slug="t", branch="harness/t", state_key=""))
        found.prepare()
        return found, target, json.loads(found.hook_settings())

    plain, _, settings = engine()
    assert list(settings["hooks"]) == ["PreToolUse"] and len(settings["hooks"]["PreToolUse"]) == 1
    assert "env" not in settings and not plain.ow_path

    refusing, target, settings = engine(ow_hook="refuse", shell_timeout=900)
    assert target.uploads("/tmp/burst-harness/ow_policy.py") == [open(ow_policy.__file__).read()]
    assert target.uploads("/tmp/burst-harness/ow-log.jsonl") == [""]
    hooks = [h["hooks"][0]["command"] for h in settings["hooks"]["PreToolUse"]]
    assert hooks[1] == ("python3 /tmp/burst-harness/ow_policy.py --mode refuse --phase pre "
                        "--log /tmp/burst-harness/ow-log.jsonl --shell-timeout 900 --ow-limit 600")
    assert settings["env"] == {"BASH_DEFAULT_TIMEOUT_MS": "900000", "BASH_MAX_TIMEOUT_MS": "900000",
                               "OUTWAIT_SHELL_TIMEOUT": "600s", "OUTWAIT_TAGS": ow_hook.TAG}
    assert "outwait (`ow`) is installed" in refusing.rules() and "(900s unless you give it one)" in refusing.rules()

    _, _, settings = engine(ow_hook="advise", shell_timeout=60)
    assert [h["hooks"][0]["command"].split("--phase ")[1].split()[0] for h in settings["hooks"]["PostToolUse"]] \
        == ["post"]
    assert "--mode advise --phase pre" in settings["hooks"]["PreToolUse"][1]["hooks"][0]["command"]
    assert settings["env"] == {"BASH_DEFAULT_TIMEOUT_MS": "60000", "BASH_MAX_TIMEOUT_MS": "600000",
                               "OUTWAIT_SHELL_TIMEOUT": "60s", "OUTWAIT_TAGS": ow_hook.TAG}

    from harness.claude_code import ClaudeCodeError

    with pytest.raises(ClaudeCodeError, match="Strands engine only"):
        engine(ow_hook="run")

    prompted, _, settings = engine(ow_hook="prompt")
    assert len(settings["hooks"]["PreToolUse"]) == 1 and "outwait (`ow`) is installed" in prompted.rules()
    assert "outwait" not in plain.rules()

    # ow_tell_limit alone: ow is told, and the model hears nothing of it.
    telling, _, settings = engine(ow_tell_limit=True)
    assert settings["env"] == {"OUTWAIT_SHELL_TIMEOUT": "120s", "OUTWAIT_TAGS": ow_hook.TAG}
    assert list(settings["hooks"]) == ["PreToolUse"] and len(settings["hooks"]["PreToolUse"]) == 1
    assert "outwait" not in telling.rules()



@pytest.mark.parametrize(("env", "seconds"), [
    ("1800000,3600000", 1800),  # the sandbox image's: 30 minutes, up to an hour
    ("1800000,", 600),  # no most of its own: Claude Code's 10 minutes
    (",", 120),  # neither: Claude Code's own 2 minutes
    ("soon,", 120),
])
def test_claude_codes_hook_and_note_take_the_bash_default_the_target_gives_it(env, seconds):
    from harness.claude_code import ClaudeCodeEngine
    from harness.context import HarnessContext
    from harness.exec_target import CommandResult

    class Target(FakeTarget):
        def run_shell(self, command, *, check=True, stdin=None, cwd=None):
            if "BASH_DEFAULT_TIMEOUT_MS" in command:
                self.calls.append((command, stdin))
                return CommandResult(0, env, "")
            return super().run_shell(command, check=check, stdin=stdin, cwd=cwd)

    def engine(**settings):
        target = Target(repo="/workspace/repo")
        found = ClaudeCodeEngine(HarnessContext(target=target, cfg=HarnessConfig(engine="claude-code", **settings),
                                                slug="t", branch="harness/t", state_key=""))
        found.prepare()
        return found, target

    refusing, target = engine(ow_hook="refuse")
    settings = json.loads(refusing.hook_settings())
    assert settings["hooks"]["PreToolUse"][1]["hooks"][0]["command"].endswith(
        f"--shell-timeout {seconds} --ow-limit {min(seconds, 600)}")
    # The target's Bash default is left as it is; ow is told of it, up to what a background command gets.
    assert settings["env"] == {"OUTWAIT_SHELL_TIMEOUT": f"{min(seconds, 600)}s", "OUTWAIT_TAGS": ow_hook.TAG}
    assert f"({seconds}s unless you give it one)" in refusing.rules()
    assert sum("BASH_DEFAULT_TIMEOUT_MS" in command for command, _ in target.calls) == 1  # looked up once

    set_here, target = engine(ow_hook="refuse", shell_timeout=900)  # shell_timeout set: it is the Bash default
    assert "(900s unless you give it one)" in set_here.rules()
    assert not any("BASH_DEFAULT_TIMEOUT_MS" in command for command, _ in target.calls)
    off, target = engine()
    off.rules(), off.hook_settings()
    assert not any("BASH_DEFAULT_TIMEOUT_MS" in command for command, _ in target.calls)  # off: never asked


def test_claude_codes_bash_calls_are_capped_and_the_ones_that_asked_for_more_counted():
    from harness.claude_code import ClaudeCodeEngine
    from harness.context import HarnessContext

    def engine(**settings):
        ctx = HarnessContext(target=FakeTarget(repo="/workspace/repo"), slug="t", branch="harness/t", state_key="",
                             cfg=HarnessConfig(engine="claude-code", **settings))
        found = ClaudeCodeEngine(ctx)
        found.prepare()
        return found, ctx

    capped, ctx = engine(shell_timeout_max=600, ow_hook="refuse")
    settings = json.loads(capped.hook_settings())
    assert settings["env"] == {"BASH_DEFAULT_TIMEOUT_MS": "120000", "BASH_MAX_TIMEOUT_MS": "600000",
                               "OUTWAIT_SHELL_TIMEOUT": "120s", "OUTWAIT_TAGS": ow_hook.TAG}
    assert "(120s unless you give it one, at most 600s)" in capped.rules()
    for given in ({"timeout": 1_200_000}, {"timeout": 600_000}, {}, {"timeout": 1_200_000, "run_in_background": True}):
        capped._on_line(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": "make", **given}}]}}))
    assert ow_hook.numbers(ctx, timeouts_known=False, capped_known=True)["shell_timeout_capped"] \
        == {"max": 600, "count": 1, "asked": [1200.0]}

    low, _ = engine(shell_timeout=900, shell_timeout_max=60, ow_hook="refuse")  # the default is capped too
    settings = json.loads(low.hook_settings())
    assert settings["env"] == {"BASH_DEFAULT_TIMEOUT_MS": "60000", "BASH_MAX_TIMEOUT_MS": "60000",
                               "OUTWAIT_SHELL_TIMEOUT": "60s", "OUTWAIT_TAGS": ow_hook.TAG}
    assert settings["hooks"]["PreToolUse"][1]["hooks"][0]["command"].endswith("--shell-timeout 60 --ow-limit 60")


# --- the prompt's text ---------------------------------------------------------------------------------------------


def test_ow_note_replaces_the_paragraph_or_leaves_it_out(monkeypatch):
    own = "Run builds and tests with `ow run --wait -- COMMAND`. {as it is}"
    assert ow_hook.note(HarnessConfig(ow_hook="prompt", ow_note=own)) == f"\n\n{own}"
    assert ow_hook.note(HarnessConfig(ow_note=own)) == ""  # off: nothing is said of ow
    assert "outwait (`ow`) is installed" in ow_hook.note(HarnessConfig(ow_hook="prompt"))
    monkeypatch.setenv("HARNESS_OW_NOTE", "")  # set, and empty
    monkeypatch.setenv("HARNESS_OW_HOOK", "prompt")
    cfg = HarnessConfig()._merge(HarnessConfig()._env_values(), source="environment")
    assert cfg.ow_note == "" and ow_hook.note(cfg) == ""


def test_the_prompts_line_about_the_shells_timeout_says_the_cap():
    assert ow_hook.shell_limit(HarnessConfig()) == (
        "The shell stops a command after 120 seconds unless you pass a longer `timeout` (in seconds): give a build or "
        "a test run as long as it needs, rather than backgrounding it.")
    assert ow_hook.shell_limit(HarnessConfig(), advice=False).endswith("longer `timeout` (in seconds).")
    assert ow_hook.shell_limit(HarnessConfig(shell_timeout_max=600)) == (
        "The shell stops a command after 120 seconds unless you pass a longer `timeout` (in seconds, at most 600).")
    for timeout in (120, 900):
        assert ow_hook.shell_limit(HarnessConfig(shell_timeout=timeout, shell_timeout_max=120)) == (
            "The shell stops a command after 120 seconds, whatever `timeout` you pass.")


# --- the Strands engine, a burst at a time -------------------------------------------------------------------------


def _burst(tmp_path, origin, name, script, capsys):
    server, requests = fake_llama.serve(script)
    try:
        work = tmp_path / name
        git(tmp_path, "clone", "-q", str(origin), str(work))
        cli.main(["--provider", "llamacpp", "--base-url", f"http://127.0.0.1:{server.server_port}",
                  "--repo", str(work), "start", name, "--task", "Build it."])
        out = capsys.readouterr().out
        return requests, json.loads(out.split("HARNESS_RESULT ", 1)[1].splitlines()[0]), out
    finally:
        server.shutdown()


def _results(requests):
    """Every tool result the model was sent, in order: the last request has them all."""
    return [json.dumps(message.get("content")) for message in requests[-1].get("messages", [])
            if message.get("role") == "tool"]


PAUSE = [{"tool": "pause_for_review", "args": {"summary": "s", "next_step": "n"}}, {"text": "Paused."}]


def test_a_strands_burst_refuses_a_filtered_build_and_records_what_the_model_did(
        tmp_path, origin, fake_ow, monkeypatch, capsys):
    monkeypatch.setenv("HARNESS_OW_HOOK", "refuse")
    monkeypatch.setenv("FAKE_OW_JOBS", json.dumps([{"id": "test-1", "argv": ["cargo", "test"], "elapsed_s": 40.0}]))
    script = [{"tool": "shell", "args": {"command": "echo cargo test output | tail -5"}},
              {"tool": "shell", "args": {"command": "ow run --name test --wait --timeout 100s -- cargo test"}}, *PAUSE]
    requests, result, out = _burst(tmp_path, origin, "t1", script, capsys)
    sent = json.dumps(requests)
    assert "outwait (`ow`) is installed" in sent  # the prompt's paragraph
    results = _results(requests)
    assert any("Not run. The pipe hides" in r for r in results)
    assert not any("cargo test output" in r for r in results)  # it did not run
    assert any("ow run --name test --wait --timeout 100s -- cargo test" in r for r in results)  # the fake ow's echo
    ow = result["metrics"]["ow"]
    assert (ow["mode"], ow["refused"], ow["next"]["ow"]) == ("refuse", 1, 1)
    # The job the fake ow says is still running: recorded and stopped before the commit.
    assert ow["left_running"] == [{"id": "test-1", "argv": "cargo test", "seconds": 40.0, "stopped": True}]
    assert ["kill", "test-1", "--grace", "5s"] in fake_ow()
    assert "Stopped 1 ow job(s) left running: test-1." in out
    assert result["metrics"]["shell_timeouts"] == {"count": 0, "seconds": 0}


def test_a_strands_burst_advises_after_a_command_runs(tmp_path, origin, fake_ow, monkeypatch, capsys):
    monkeypatch.setenv("HARNESS_OW_HOOK", "advise")
    script = [{"tool": "shell", "args": {"command": "echo cargo test output | tail -5"}}, *PAUSE]
    requests, result, _ = _burst(tmp_path, origin, "t1", script, capsys)
    advised = [r for r in _results(requests) if "cargo test output" in r]
    assert advised and "[harness] outwait: The pipe hides" in advised[0]  # it ran, with the advice after
    assert result["metrics"]["ow"]["advised"] == 1 and result["metrics"]["ow"]["left_running"] == []


def test_a_strands_burst_in_run_runs_owns_line_instead(tmp_path, origin, fake_ow, monkeypatch, capsys):
    monkeypatch.setenv("HARNESS_OW_HOOK", "run")
    script = [{"tool": "shell", "args": {"command": "echo cargo test output | tail -5"}},
              {"tool": "shell", "args": {"command": "echo NOLINE | tail -1"}}, *PAUSE]
    requests, result, _ = _burst(tmp_path, origin, "t1", script, capsys)
    results = _results(requests)
    assert "ran-by-ow" in results[0] and "cargo test output" not in results[0]  # ow's line ran in its place
    assert "[harness] outwait: this ran as `echo ran-by-ow`" in results[0]
    assert "Not run." in results[1]  # no line for it: refused
    ow = result["metrics"]["ow"]
    assert (ow["rewritten"], ow["refused"], ow["no_line"], ow["next"]["other"]) == (1, 1, 1, 1)


def test_with_ow_hook_off_nothing_is_asked_and_a_shell_timeout_is_counted(
        tmp_path, origin, fake_ow, monkeypatch, capsys):
    monkeypatch.setenv("HARNESS_SHELL_TIMEOUT", "1")
    script = [{"tool": "shell", "args": {"command": "sleep 5"}},
              {"tool": "shell", "args": {"command": "echo x | tail -1"}}, *PAUSE]
    requests, result, _ = _burst(tmp_path, origin, "t1", script, capsys)
    sent = json.dumps(requests)
    assert "stops a command after 1 seconds" in sent and "outwait" not in sent
    assert any("timed out after 1" in r for r in _results(requests))
    assert result["metrics"]["shell_timeouts"] == {"count": 1, "seconds": 1.0}
    assert result["metrics"]["ow"] is None
    assert fake_ow() == []  # never asked: no check, and no jobs looked for


def test_a_strands_burst_cuts_the_models_timeout_to_the_cap_and_counts_it(
        tmp_path, origin, fake_ow, monkeypatch, capsys):
    monkeypatch.setenv("HARNESS_SHELL_TIMEOUT_MAX", "1")
    script = [{"tool": "shell", "args": {"command": "sleep 5", "timeout": 300}},
              {"tool": "shell", "args": {"command": "echo quick"}}, *PAUSE]
    requests, result, _ = _burst(tmp_path, origin, "t1", script, capsys)
    assert "stops a command after 1 seconds, whatever `timeout` you pass" in json.dumps(requests)
    assert any("timed out after 1" in r for r in _results(requests))
    assert result["metrics"]["shell_timeouts"] == {"count": 1, "seconds": 1.0}
    assert result["metrics"]["shell_timeout_capped"] == {"max": 1, "count": 1, "asked": [300]}


@pytest.mark.parametrize("mode", ["prompt", "off"])
def test_each_strands_shell_call_is_told_its_own_timeout(tmp_path, origin, fake_ow, monkeypatch, capsys, mode):
    monkeypatch.setenv("HARNESS_OW_HOOK", mode)
    monkeypatch.setenv("HARNESS_SHELL_TIMEOUT_MAX", "600")
    monkeypatch.setenv("OUTWAIT_SHELL_TIMEOUT", "7s")  # the environment's own: the call's goes over it
    say = "echo limit=$OUTWAIT_SHELL_TIMEOUT"
    script = [{"tool": "shell", "args": {"command": say}}, {"tool": "shell", "args": {"command": say, "timeout": 180}},
              {"tool": "shell", "args": {"command": say, "timeout": 1200}}, *PAUSE]
    requests, _, _ = _burst(tmp_path, origin, "t1", script, capsys)
    told = [found for r in _results(requests) for found in re.findall(r"limit=(\w+)", r)]
    assert told == (["120s", "180s", "600s"] if mode == "prompt" else ["7s"] * 3)


@pytest.mark.parametrize(("version", "told"), [("0.7.0", True), ("0.3.0", False)])
def test_ow_tell_limit_tells_ow_with_the_hook_off_and_stops_the_runs_jobs(
        tmp_path, origin, fake_ow, monkeypatch, capsys, version, told):
    monkeypatch.setenv("HARNESS_OW_TELL_LIMIT", "true")
    monkeypatch.setenv("FAKE_OW_VERSION", version)
    monkeypatch.setenv("FAKE_OW_JOBS", json.dumps([{"id": "cargo-test-1", "argv": ["cargo", "test"], "elapsed_s": 3}]))
    monkeypatch.delenv("OUTWAIT_SHELL_TIMEOUT", raising=False)
    monkeypatch.delenv("OUTWAIT_TAGS", raising=False)
    script = [{"tool": "shell", "args": {"command": "echo limit=$OUTWAIT_SHELL_TIMEOUT tags=$OUTWAIT_TAGS.",
                                         "timeout": 180}}, *PAUSE]
    requests, result, out = _burst(tmp_path, origin, "t1", script, capsys)
    asked = fake_ow()
    assert ["suggest"] not in [args[:1] for args in asked] and "outwait" not in json.dumps(requests[0])
    if told:
        assert any(f"limit=180s tags={ow_hook.TAG}." in r for r in _results(requests))
        assert ["ls", "--all", "--state", ow_hook.LIVE, "--tag", ow_hook.TAG, "--json"] in asked
        assert ["kill", "cargo-test-1", "--grace", "5s"] in asked
        assert [job["id"] for job in result["metrics"]["ow"]["left_running"]] == ["cargo-test-1"]
    else:  # its waits would outlast the call
        assert "no ow 0.5.0 or later here" in out and any("limit= tags=." in r for r in _results(requests))
        assert [args[0] for args in asked] == ["--version"]


def test_a_repo_may_turn_ow_tell_limit_on_and_only_then_does_it_change_the_configs_hash():
    from harness.metrics import config_label

    on = HarnessConfig.load("ow_tell_limit = true", {})
    assert on.ow_tell_limit and not HarnessConfig().ow_tell_limit
    assert config_label(on)["hash"] != config_label(HarnessConfig())["hash"]


# --- the Strands adapter, alone --------------------------------------------------------------------------------------


def test_a_timeout_the_model_gave_is_kept_and_a_check_that_fails_lets_the_line_run():
    class Target:
        def run_shell(self, command, check=True):
            return SimpleNamespace(returncode=127, stdout="", stderr="ow: not found")

    hook = ow_hook.OwHook(Target(), HarnessConfig(shell_timeout=900, ow_hook="refuse"),
                          ow_policy.Record("refuse"))
    given = SimpleNamespace(tool_use={"name": "shell", "toolUseId": "1",
                                      "input": {"command": FILTERED, "timeout": 30}})
    assert type(hook.before_tool_call(given)).__name__ == "Proceed"  # no ow: runs, with its own timeout
    none = SimpleNamespace(tool_use={"name": "sandbox_shell", "toolUseId": "2", "input": {"command": "make"}})
    action = hook.before_tool_call(none)
    action.apply(none)
    assert none.tool_use["input"]["timeout"] == 900
    other = SimpleNamespace(tool_use={"name": "file_read", "toolUseId": "3", "input": {"path": "x"}})
    assert type(hook.before_tool_call(other)).__name__ == "Proceed"


def test_a_rewritten_line_is_given_time_for_its_waits():
    class Target:
        def run_shell(self, command, check=True):
            return SimpleNamespace(returncode=1, stdout=json.dumps({"suggestions": [REFUSE], "line": "L ow wait x"}),
                                   stderr="")

    for given, expected in ((None, 160), (30, 160)):  # 160s or more of its own: run as it is (set_aside)
        hook = ow_hook.OwHook(Target(), HarnessConfig(ow_hook="run"), ow_policy.Record("run"))
        event = SimpleNamespace(tool_use={"name": "shell", "toolUseId": "1",
                                          "input": {"command": FILTERED, **({"timeout": given} if given else {})}})
        hook.before_tool_call(event).apply(event)
        assert event.tool_use["input"] == {"command": "L ow wait x", "timeout": expected}


def test_a_call_whose_own_waits_outlast_it_is_given_the_time_in_run_and_refused_in_refuse():
    class Target:
        def run_shell(self, command, check=True):
            return SimpleNamespace(returncode=0, stdout="", stderr="")  # ow has nothing to suggest

    line = "ow run --name f --wait --timeout 110s -- cargo test; ow wait f --timeout 100s"
    for given, expected in ((None, 270), (200, 270), (300, None)):
        hook = ow_hook.OwHook(Target(), HarnessConfig(ow_hook="run"), ow_policy.Record("run"))
        event = SimpleNamespace(tool_use={"name": "shell", "toolUseId": "1",
                                          "input": {"command": line, **({"timeout": given} if given else {})}})
        action = hook.before_tool_call(event)
        if expected is None:  # 210s of waits fit in 300s
            assert type(action).__name__ == "Proceed"
            continue
        action.apply(event)
        assert event.tool_use["input"] == {"command": line, "timeout": expected}
        assert "it was given 270s" in hook.advice["1"]

    hook = ow_hook.OwHook(Target(), HarnessConfig(ow_hook="refuse", shell_timeout=150), ow_policy.Record("refuse"))
    refused = hook.before_tool_call(SimpleNamespace(tool_use={"name": "shell", "toolUseId": "2",
                                                              "input": {"command": line}}))
    assert type(refused).__name__ == "Deny" and "after 150s" in refused.reason


def test_a_cap_holds_for_the_check_and_for_the_time_run_gives_a_call():
    class Target:
        def run_shell(self, command, check=True):
            return SimpleNamespace(returncode=0, stdout="", stderr="")  # ow has nothing to suggest

    def ask(mode, timeout, most):
        hook = ow_hook.OwHook(Target(), HarnessConfig(ow_hook=mode, shell_timeout_max=most), ow_policy.Record(mode))
        event = SimpleNamespace(tool_use={"name": "shell", "toolUseId": "1", "input": {
            "command": "ow wait f --timeout 200s", "timeout": timeout}})
        return hook, event, hook.before_tool_call(event)

    hook, _, refused = ask("refuse", 300, 120)  # its 300s would have held the waits, the cap's 120s don't
    assert type(refused).__name__ == "Deny" and "after 120s" in refused.reason and hook.record.capped == [300]
    hook, event, action = ask("off", "300", 120)  # quoted: the shell would take it as the number
    action.apply(event)
    assert event.tool_use["input"]["timeout"] == 120 and hook.record.capped == [300]
    hook, event, action = ask("run", 60, 230)  # lengthened, up to the cap
    action.apply(event)
    assert event.tool_use["input"]["timeout"] == 230 and "it was given 230s" in hook.advice["1"]
    assert hook.record.capped == []
    hook, event, action = ask("run", 300, 120)  # nothing to lengthen it by: told so instead
    action.apply(event)
    assert event.tool_use["input"]["timeout"] == 120 and "cut off after 120s" in hook.advice["1"]


@pytest.mark.parametrize(("version", "refused"), [("outwait 0.5.0", False), ("outwait 0.4.0", True), ("", True)])
def test_a_wait_without_a_timeout_fits_its_call_with_an_ow_that_keeps_to_the_limit(version, refused):
    asked = []

    class Target:
        def run_shell(self, command, check=True):
            asked.append(command)
            return SimpleNamespace(returncode=0, stdout=version if command == "ow --version" else "", stderr="")

    def ask(line):
        hook = ow_hook.OwHook(Target(), HarnessConfig(ow_hook="refuse"), ow_policy.Record("refuse"))
        action = hook.before_tool_call(SimpleNamespace(tool_use={"name": "shell", "toolUseId": "1",
                                                                 "input": {"command": line}}))
        return type(action).__name__ == "Deny"

    assert ask("ow run --wait -- cargo test") is refused
    assert asked[0].startswith("OUTWAIT_SHELL_TIMEOUT=120s ow suggest --json")
    assert ask("ow wait a; ow wait b") is True  # 100s each, of 120s
    assert ask("ow wait a --timeout 300s") is True  # one it was given is kept, in any version
    asked.clear()
    assert ask("ow wait a --timeout 60s") is False and "ow --version" not in asked  # no need to know


@pytest.mark.parametrize(("limit", "wait"), [(120, 100), (600, 580), (60, 50), (10, 8), (1, 1)])
def test_the_default_wait_is_ows_own_rule(limit, wait):
    assert ow_policy.default_wait(lambda shell: (0, "outwait 0.5.0\n"), limit) == wait


def test_claude_codes_hook_checks_waits_against_the_calls_timeout_but_not_in_the_background(tmp_path, fake_ow):
    log = tmp_path / "ow-log.jsonl"
    log.write_text("")
    line = "ow wait f --timeout 300s"

    def hook(**tool_input):
        return subprocess.run([sys.executable, ow_policy.__file__, "--mode", "refuse", "--phase", "pre",
                               "--log", str(log), "--shell-timeout", "200"],
                              input=json.dumps({"tool_name": "Bash", "tool_input": {"command": line, **tool_input}}),
                              capture_output=True, text=True)

    refused = hook()
    assert refused.returncode == 2 and "after 200s" in refused.stderr  # the default it was told of
    assert hook(timeout=400_000).returncode == 0  # the call's own, in milliseconds
    assert hook(timeout=100_000).returncode == 2
    assert hook(run_in_background=True).returncode == 0  # returns at once: nothing to outlast


def test_claude_codes_hook_tells_ow_when_the_call_runs_in_the_background(tmp_path, fake_ow):
    # ow lets a wait loop or a sleep pass in the background, and still refuses a filtered build there.
    asked = []
    ow_policy.suggestions(lambda shell: (asked.append(shell), (0, ""))[1], LOOP, background=True)
    assert asked == [f"ow suggest --json --background -- {shlex.quote(LOOP)}"]
    log = tmp_path / "ow-log.jsonl"
    log.write_text("")

    def hook(**tool_input):
        return subprocess.run([sys.executable, ow_policy.__file__, "--mode", "refuse", "--phase", "pre",
                               "--log", str(log)],
                              input=json.dumps({"tool_name": "Bash", "tool_input": {"command": FILTERED, **tool_input}}),
                              capture_output=True, text=True)

    assert hook(run_in_background=True).returncode == 2
    assert hook().returncode == 2
    hook(run_in_background="yes")  # only true is the background (the third try, let through)
    suggests = [args for args in fake_ow() if args[:1] == ["suggest"]]
    assert suggests == [["suggest", "--json", "--background", "--", FILTERED],
                        ["suggest", "--json", "--", FILTERED], ["suggest", "--json", "--", FILTERED]]


def test_jobs_left_running_are_not_looked_for_with_ow_hook_off_or_without_ow():
    calls = []

    class Target:
        def __init__(self, out):
            self.out = out

        def run_shell(self, command, check=True):
            calls.append(command)
            return SimpleNamespace(returncode=0, stdout=self.out, stderr="")

    off = SimpleNamespace(cfg=HarnessConfig(), target=Target(""), ow=None)
    ow_hook.stop_jobs(off)
    assert calls == [] and off.ow is None
    without = SimpleNamespace(cfg=HarnessConfig(ow_hook="prompt"), target=Target(""), ow=None)
    ow_hook.stop_jobs(without)  # `command -v ow` failed: the shell printed nothing
    assert len(calls) == 1 and without.ow is None
    assert ow_hook.numbers(without, timeouts_known=False) == {"ow": None, "shell_timeouts": None, "shell_timeout_capped": None}


def test_suggestions_are_set_aside_for_a_call_the_model_gave_a_long_timeout_of_its_own():
    assert ow_policy.OWN_TIMEOUT == 160
    for mode, acted in (("advise", "advised"), ("refuse", "refused"), ("run", "rewritten")):
        record = ow_policy.Record(mode)
        assert record.decide(FILTERED, [REFUSE], "{ ow run; }", own_timeout=600) == ("", "")
        assert record.decide(FILTERED, [REFUSE], "{ ow run; }", own_timeout=160) == ("", "")
        assert record.decide(FILTERED, [REFUSE], "{ ow run; }", own_timeout=159)[0] == acted
        assert record.decide(FILTERED, [REFUSE], "{ ow run; }")[0] == acted  # none of its own
        numbers = record.numbers()
        assert numbers["set_aside"] == 2 and numbers[acted] == 2
    # The line's own waits are still checked against it.
    line = "ow run --name f --wait --timeout 600s -- cargo test"
    over = ow_policy.over_timeout(line, 300)
    assert ow_policy.Record("refuse").decide(line, [], over=over, own_timeout=300)[0] == "refused"
    assert ow_policy.Record("run").decide(line, [], over=over, own_timeout=300) == ("lengthened", "")
    nothing = ow_policy.Record("refuse")
    assert nothing.decide("ls", [], own_timeout=600) == ("", "") and nothing.numbers()["set_aside"] == 0
    assert ow_policy.Record("prompt").decide(FILTERED, [REFUSE], own_timeout=600) == ("", "")


def test_claude_codes_hook_sets_suggestions_aside_for_the_calls_own_long_timeout(tmp_path, fake_ow):
    log = tmp_path / "ow-log.jsonl"

    def hook(**tool_input):
        return subprocess.run([sys.executable, ow_policy.__file__, "--mode", "refuse", "--phase", "pre",
                               "--log", str(log), "--shell-timeout", "600"],
                              input=json.dumps({"tool_name": "Bash", "tool_input": {"command": FILTERED,
                                                                                    **tool_input}}),
                              capture_output=True, text=True)

    assert hook(timeout=600_000).returncode == 0  # the model's own 600s, in milliseconds
    assert hook().returncode == 2  # the harness's shell_timeout is not the model's choice
    assert hook(timeout=100_000).returncode == 2
    numbers = ow_policy.Record.from_lines("refuse", log.read_text()).numbers()
    assert (numbers["set_aside"], numbers["refused"]) == (1, 2)
    assert numbers["next"]["same"] == 1  # the set-aside call was no decision: only the refusal is followed


def test_a_strands_call_with_a_long_timeout_of_its_own_runs_as_it_is():
    class Target:
        def run_shell(self, command, check=True):
            return SimpleNamespace(returncode=1, stdout=json.dumps({"suggestions": [REFUSE], "line": "L"}),
                                   stderr="")

    record = ow_policy.Record("run")
    hook = ow_hook.OwHook(Target(), HarnessConfig(ow_hook="run", shell_timeout=600), record)
    own = SimpleNamespace(tool_use={"name": "shell", "toolUseId": "1", "input": {"command": FILTERED, "timeout": 600}})
    assert type(hook.before_tool_call(own)).__name__ == "Proceed" and own.tool_use["input"]["command"] == FILTERED
    given = SimpleNamespace(tool_use={"name": "shell", "toolUseId": "2", "input": {"command": FILTERED}})
    hook.before_tool_call(given).apply(given)  # the harness's 600s is not the model's own: rewritten
    assert given.tool_use["input"] == {"command": "L", "timeout": 600}
    assert (record.numbers()["set_aside"], record.numbers()["rewritten"]) == (1, 1)


# --- an `ow run` of a command already running -----------------------------------------------------------------------

OWS_LINE = ("{ __ow=$(ow run --quiet --name test --io pipes -- sh -c 'exec \"$@\" 2>&1' sh cargo test) && "
            "{ __ow_rc=0; ow wait \"$__ow\" --tail 0 --timeout 100s >/dev/null || __ow_rc=$?; "
            "ow read \"$__ow\" --max-bytes 0 | tail -5; (exit $__ow_rc); }; }")
TEST_JOB = {"id": "test-1", "argv": ["sh", "-c", 'exec "$@" 2>&1', "sh", "cargo", "test"], "cwd": "/w",
            "state": "running", "elapsed_s": 212.4, "created_unix_ms": 1}


def test_an_ow_run_of_a_command_already_running_waits_on_that_job_instead():
    now = ow_policy.Running("/w", [TEST_JOB])
    found = ow_policy.duplicate(OWS_LINE, now)  # ow's own line: the job it starts is printed, not started
    assert found["code"] == "already_running" and found["refuse"] and found["job"] == "test-1"
    assert found["line"] == OWS_LINE.replace(
        "ow run --quiet --name test --io pipes -- sh -c 'exec \"$@\" 2>&1' sh cargo test", "echo test-1")
    assert "`cargo test` is already running as ow job test-1 for 212s" in found["why"]
    assert "`ow wait test-1 --timeout 100s`" in found["use"] and "`ow kill test-1` first" in found["use"]

    waited = ow_policy.duplicate("ow run --name t --wait --timeout 300s --tail 5 --io pipes -- cargo test; echo rc=$?",
                                 now)  # one that waited: waits with its own wait options
    assert waited["line"] == "ow wait test-1 --timeout 300s --tail 5; echo rc=$?"
    assert ow_policy.duplicate("ow run --wait --timeout=2m cargo test\necho x", now)["line"] == \
        "ow wait test-1 --timeout=2m\necho x"  # no `--`, an option's `=`, and a second line
    assert ow_policy.duplicate("cd /w && ow run --cwd /w -- cargo test", now) is not None  # --cwd says where

    for line in ("ow run -- cargo test --release", "cd sub && ow run -- cargo test", "ow run --cwd sub -- cargo test",
                 "cargo test | tail -5", "echo ow run -- cargo test"):
        assert ow_policy.duplicate(line, now) is None, line
    assert ow_policy.duplicate("ow run -- cargo test", ow_policy.Running("/other", [TEST_JOB])) is None
    assert ow_policy.duplicate("ow run -- cargo test", None) is None

    # Looked up after the line ran (Claude Code's advise): its own job is one of them, so it takes two.
    assert ow_policy.duplicate("ow run -- cargo test", ow_policy.Running("/w", [TEST_JOB], started=True)) is None
    new = {**TEST_JOB, "id": "test-2", "created_unix_ms": 2}
    after = ow_policy.duplicate("ow run -- cargo test", ow_policy.Running("/w", [new, TEST_JOB], started=True))
    assert after["job"] == "test-1" and "this call started another (test-2)" in after["why"]
    assert "`ow kill test-2` stops the new one" in after["use"]


def test_each_mode_acts_on_a_command_already_running():
    now = ow_policy.Running("/w", [TEST_JOB])
    line = "ow run --name t --wait --timeout 100s -- cargo test"
    advised = ow_policy.Record("advise").decide(line, [], now=now)
    assert advised[0] == "advised" and "already running as ow job test-1" in advised[1]
    refusing = ow_policy.Record("refuse")
    action, reason = refusing.decide(line, [], now=now)
    assert action == "refused" and reason.startswith("Not run. `cargo test` is already running")
    refusing.decide(line, [], now=now)
    assert refusing.decide(line, [], now=now) == ("overrode", "")  # the third try goes through

    running = ow_policy.Record("run")
    assert running.decide(line, [], now=now) == ("rewaited", "ow wait test-1 --timeout 100s")
    assert running.decide(line, [], now=now)[0] == "rewaited"
    assert running.decide(line, [], now=now) == ("", "")  # the third try runs as it is
    # The model's filtered build: ow's line would start what is running, so it waits on it.
    action, text = running.decide(FILTERED, [REFUSE], OWS_LINE, now=now)
    assert action == "rewaited" and "echo test-1" in text and "ow wait \"$__ow\"" in text
    numbers = running.numbers()
    assert numbers["rewaited"] == 3 and numbers["decisions"][-1]["code"] == "already_running,filtered_command"
    assert running.decide(FILTERED, [REFUSE], OWS_LINE, now=ow_policy.Running("/w")) == ("rewritten", OWS_LINE)
    for mode in ("off", "prompt"):
        assert ow_policy.Record(mode).decide(line, [], now=now) == ("", "")


def test_the_running_jobs_and_the_directory_are_looked_up_once_a_line_may_start_one():
    asked = []

    def run(shell):
        asked.append(shell)
        return 0, "/w\n" + json.dumps({"v": 1, "jobs": [TEST_JOB], "more": 0})

    assert ow_policy.running(run) == ow_policy.Running("/w", [TEST_JOB])
    assert asked == [f"pwd && {ow_policy.RUNNING}"]
    given = ow_policy.running(lambda shell: (0, json.dumps({"jobs": []})), "/here", started=True)
    assert given == ow_policy.Running("/here", [], started=True)
    assert ow_policy.running(lambda shell: (127, "")) is None  # no ow
    assert ow_policy.running(lambda shell: (0, "/w\nnot json")) is None


def test_claude_codes_hook_refuses_before_and_advises_after_an_ow_run_of_what_is_running(tmp_path, fake_ow,
                                                                                         monkeypatch):
    log = tmp_path / "ow-log.jsonl"
    here = str(tmp_path)
    monkeypatch.setenv("FAKE_OW_JOBS", json.dumps([{**TEST_JOB, "cwd": here}]))
    line = "ow run --name t --wait --timeout 100s -- cargo test"

    def hook(mode, phase):
        return subprocess.run([sys.executable, ow_policy.__file__, "--mode", mode, "--phase", phase, "--log", str(log)],
                              input=json.dumps({"tool_name": "Bash", "cwd": here, "tool_input": {"command": line}}),
                              capture_output=True, text=True)

    refused = hook("refuse", "pre")
    assert refused.returncode == 2 and "already running as ow job test-1" in refused.stderr
    assert hook("advise", "post").stdout == ""  # after: its own job is the one running
    monkeypatch.setenv("FAKE_OW_JOBS", json.dumps([{**TEST_JOB, "cwd": here},
                                                   {**TEST_JOB, "id": "test-2", "cwd": here, "created_unix_ms": 2}]))
    advised = json.loads(hook("advise", "post").stdout)["hookSpecificOutput"]["additionalContext"]
    assert "this call started another (test-2)" in advised
    assert [args[:1] for args in fake_ow()].count(["ls"]) == 3  # looked up once a call


def test_a_strands_burst_in_run_waits_on_the_job_already_running():
    asked = []

    class Target:
        def run_shell(self, command, check=True):
            asked.append(command)
            if "ow suggest" in command:
                found = "| tail" in command
                return SimpleNamespace(returncode=int(found), stderr="",
                                       stdout=json.dumps({"suggestions": [REFUSE], "line": OWS_LINE} if found else {}))
            return SimpleNamespace(returncode=0, stdout="/w\n" + json.dumps({"jobs": [TEST_JOB]}), stderr="")

    record = ow_policy.Record("run")
    hook = ow_hook.OwHook(Target(), HarnessConfig(ow_hook="run"), record)
    event = SimpleNamespace(tool_use={"name": "shell", "toolUseId": "1", "input": {"command": FILTERED}})
    hook.before_tool_call(event).apply(event)
    assert "echo test-1" in event.tool_use["input"]["command"] and event.tool_use["input"]["timeout"] == 160
    assert "already running as ow job test-1" in hook.advice["1"] and "`ow kill test-1`" in hook.advice["1"]
    assert record.numbers()["rewaited"] == 1 and record.decisions[-1]["job"] == "test-1"
    assert asked[1] == f"pwd && {ow_policy.RUNNING}"
    asked.clear()
    plain = SimpleNamespace(tool_use={"name": "shell", "toolUseId": "2", "input": {"command": "cargo build"}})
    hook.before_tool_call(plain)
    assert len(asked) == 1  # nothing that may start a job: no lookup
