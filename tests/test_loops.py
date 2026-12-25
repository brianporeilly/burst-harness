"""Noticing a loop: the same call failing the same way is told at loop_warn, and stopped at loop_stop."""

import json

from harness import cli, loops
from harness.config import HarnessConfig

from . import fake_llama
from .conftest import git
from .test_agents import llama  # noqa: F401 -- the fixture

FAIL = {"tool": "shell", "args": {"command": "echo 'test_x failed in 0.52s' >&2; false"}}


def _result(out):
    return json.loads(out.split("HARNESS_RESULT ", 1)[1].splitlines()[0])


def _said(request):
    return json.dumps(request["messages"])


def test_a_lead_failing_the_same_way_is_warned_then_paused(tmp_path, origin, llama, capsys):  # noqa: F811
    work = tmp_path / "work"
    git(tmp_path, "clone", "-q", str(origin), str(work))
    url, requests = llama([FAIL] * 10 + [{"text": "done"}])
    code = cli.main(["--provider", "llamacpp", "--base-url", url, "--repo", str(work), "start", "t1", "--task", "Go."])
    result = _result(capsys.readouterr().out)
    assert code == cli.EXIT_DONE and result["state"] == "paused" and len(requests) == 5
    assert result["said"]["loop"].startswith("the same shell call failed the same way 5 times")
    assert "failed the same way 3 times" not in _said(requests[2]) and "failed the same way 3 times" in _said(requests[3])
    assert "Stopped in a loop" in (work / "docs" / "tasks" / "t1.md").read_text()


def test_a_delegate_in_a_loop_is_stopped_and_its_lead_goes_on(tmp_path, origin, llama, capsys):  # noqa: F811
    work = tmp_path / "work"
    git(tmp_path, "clone", "-q", str(origin), str(work))
    helper, helper_requests = llama([FAIL] * 10 + [{"text": "helped"}])
    lead, lead_requests = llama([{"tool": "delegate", "args": {"to": "helper", "task": "Fix it."}},
                                 {"tool": "pause_for_review", "args": {"summary": "s", "next_step": "n"}},
                                 {"text": "Paused."}])
    scenario = tmp_path / "scenario.toml"
    scenario.write_text(f'provider = "llamacpp"\nbase_url = "{lead}"\ndelegate_to = ["helper"]\n'
                        f'[agents.helper]\nprovider = "llamacpp"\nbase_url = "{helper}"\nmodel_id = "helper"\n'
                        'use_for = "helping"\n')
    cli.main(["--config", str(scenario), "--repo", str(work), "start", "t1", "--task", "Go."])
    result = _result(capsys.readouterr().out)
    assert len(helper_requests) == 5 and "helper was stopped in a loop" in fake_llama._text(
        lead_requests[1]["messages"][-1]["content"])
    assert result["state"] == "paused" and "loop" not in result["said"]  # the lead paused of its own accord


def test_what_counts_as_the_same_failure():
    watch = loops.Loops(HarnessConfig())

    def shell(code, text):
        return {"status": "success", "content": [{"json": {"output": "", "error": text, "exit_code": code}}]}

    assert watch.note("shell", {"command": "pytest"}, shell(1, "1 failed in 0.52s")) == 1
    assert watch.note("shell", {"command": "pytest"}, shell(1, "1 failed in 0.61s")) == 2  # durations aside
    assert watch.note("shell", {"command": "pytest"}, shell(1, "2 failed in 0.61s")) == 1  # a different failure
    assert watch.note("shell", {"command": "pytest -x"}, shell(1, "1 failed in 0.61s")) == 1  # a different call
    assert watch.note("shell", {"command": "pytest"}, shell(0, "1 passed")) == 0  # success is never counted
    assert watch.note("read", {"path": "x"}, {"status": "error", "content": [{"text": "no such file"}]}) == 1
    assert watch.note("edit", {"path": "x"}, None, ValueError("old_str not found")) == 1
    assert watch.reason == ""

    off = loops.Loops(HarnessConfig(loop_warn=0, loop_stop=0))
    for _ in range(9):
        off.note("shell", {"command": "false"}, shell(1, ""))
    assert off.reason == ""


def test_retrying_between_new_work_is_not_a_loop_but_padding_it_is():
    """local-llm-benchmark's false stops: a service down on purpose, retried now and then between other work."""
    def ok(text="ok"):
        return {"status": "success", "content": [{"text": text}]}

    down = {"status": "error", "content": [{"text": "invite service unavailable: SMTP relay refused"}]}

    watch = loops.Loops(HarnessConfig())
    for n in range(9):  # 9 failures, each after a call that hadn't worked before
        watch.note("shell", {"command": f"step {n}"}, ok())
        assert watch.note("send_invite", {"to": "a@example.com"}, down) == n + 1  # the warning still counts all
    assert watch.reason == ""

    padded = loops.Loops(HarnessConfig())  # the same successful call between: nothing new worked
    for _ in range(5):
        padded.note("shell", {"command": "ls"}, ok())
        padded.note("send_invite", {"to": "a@example.com"}, down)
    assert padded.reason.startswith("the same send_invite call failed the same way 5 times with nothing new")

    other = loops.Loops(HarnessConfig())  # another failure between doesn't reset it either
    for n in range(5):
        other.note("read", {"path": f"missing{n}"}, {"status": "error", "content": [{"text": "no such file"}]})
        other.note("send_invite", {"to": "a@example.com"}, down)
    assert other.reason


RECAPS = [
    "The picture is now clear. The roadmap review and agent-workflow scaffolding are already merged in PR #1, so "
    "this session's job is Phase 0 tooling: the cargo workspace, the toolchain pin and CI. The build cache is empty.",
    "Now I have the full picture. Roadmap review plus agent-workflow scaffolding (AGENTS.md, docs/agents) were "
    "merged in PR #1; this session's job is the cargo workspace, toolchain pin and CI for Phase 0. Build cache empty.",
    "I now have full clarity. Summary: the roadmap review and the agent-workflow scaffolding are merged (PR #1). "
    "This session's job: Phase 0, the cargo workspace, toolchain pin, CI. The build cache is empty, so builds are slow.",
    "This is very clear now. The roadmap review and agent-workflow scaffolding already merged in PR #1. The job of "
    "this session is Phase 0: cargo workspace, toolchain pin, CI. The build cache is empty.",
]
WORK = [
    "Fixing the borrow in deal_damage: take the attack by value so callers can hold the unit mutably meanwhile.",
    "The A* search hangs on a closed grid: the open set never empties because visited nodes are pushed again.",
    "Adding a test for line of sight across diagonal walls, then running cargo test for rift_core alone.",
    "The CI workflow needs the pinned toolchain: reading rust-toolchain.toml and matching it in the action.",
]


def test_replies_restating_the_same_summary_are_a_loop():
    from harness.loops import Repeats

    repeats = Repeats()
    told = [repeats.note(text) for text in [*WORK, *RECAPS]]
    # The first recaps only set the scene; the third repeats two before it, the fourth is a loop, told.
    assert told == [False] * 4 + [False, False, False, True]
    assert repeats.note("") is False and repeats.note("Done.") is False  # nothing, or too little, to compare

    working = Repeats()
    assert not any(working.note(text) for text in WORK * 2)  # one piece of work after another: each different


def test_the_model_is_told_in_its_next_tool_result(tmp_path, origin, monkeypatch, capsys):
    script = [{"text": text, "tool": "shell", "args": {"command": "echo ok"}} for text in RECAPS]
    script += [{"tool": "pause_for_review", "args": {"summary": "s", "next_step": "n"}}, {"text": "Paused."}]

    def run(name):
        server, requests = fake_llama.serve(script)
        try:
            work = tmp_path / name
            git(tmp_path, "clone", "-q", str(origin), str(work))
            cli.main(["--provider", "llamacpp", "--base-url", f"http://127.0.0.1:{server.server_port}",
                      "--repo", str(work), "start", name, "--task", "Build it."])
            out = capsys.readouterr().out
            return requests, json.loads(out.split("HARNESS_RESULT ", 1)[1].splitlines()[0])
        finally:
            server.shutdown()

    requests, result = run("t1")
    told = [i for i, request in enumerate(requests) if "keep restating the same summary" in json.dumps(request)]
    assert told and told[0] == 4  # after the fourth recap's call: the request that follows it
    assert result["metrics"]["repeats"] == 1

    monkeypatch.setenv("HARNESS_REPEAT_NOTICE", "false")
    requests, result = run("t2")
    assert "keep restating" not in json.dumps(requests) and result["metrics"]["repeats"] == 0


def _ok():
    return {"status": "success", "content": [{"text": "ok"}]}


def test_calls_going_round_in_a_cycle_are_found_though_each_works():
    """local-llm-benchmark's gen-11 run: snapshot, click, fill form, about 400 times over, every call working, the
    click's element reference changing now and then, record_progress called whenever nudged."""
    watch = loops.Loops(HarnessConfig())  # the defaults: window 50, ratio 0.6, stopped at the 3rd
    calls = 0
    for n in range(400):
        for name, tool_input in (("browser_snapshot", {}),
                                 ("browser_click", {"target": f"f{96 + n}e16"}),  # renumbered by each snapshot
                                 ("browser_fill_form", {"fields": [{"ref": f"f{96 + n}e21", "value": f"guess{n}"}]})):
            watch.note(name, tool_input, _ok())
            calls += 1
            if watch.reason:
                break
        if n % 10 == 0:
            watch.note("record_progress", {"done": f"tried again ({n})"}, _ok())  # neither makes nor breaks it
            assert watch.cycled == 0
        if watch.reason:
            break
    assert watch.reason.startswith("going round in a cycle: 3 times, at least 60% of 50 tool calls in a row")
    assert calls < 200 and watch.cycles.repeated >= 30
    assert loops._unref({"fields": [{"ref": "f97e16", "name": "e-mail"}], "target": "button"}) == {
        "fields": [{"ref": "#", "name": "e-mail"}], "target": "button"}  # only what looks like a reference


def test_work_that_moves_on_is_not_a_cycle():
    chunks = loops.Loops(HarnessConfig())  # reading a long file a chunk at a time, among other work
    for n in range(30):
        chunks.note("shell", {"command": f"sed -n {n * 50 + 1},{n * 50 + 50}p src/sim.rs"}, _ok())
        chunks.note("sandbox_read", {"path": f"src/part_{'abcdefghijklmnopqrstuvwxyz'[n % 26]}.rs", "offset": n}, _ok())
        assert chunks.cycled == 0
    words = "parse fold merge split rank score tally clamp round scale".split()
    edits = loops.Loops(HarnessConfig(cycle_window=12, cycle_ratio=0.8, cycle_stop=2))  # an edit, then the same
    for n in range(100):  # test run, again and again: half of it new
        edits.note("edit", {"path": "src/sim.rs", "old": f"fn {words[n % 10]}_{words[n // 10]}",
                            "new": f"fn {words[n // 10]}_{words[n % 10]}_v"}, _ok())
        edits.note("shell", {"command": "cargo test -q"}, _ok())
        assert edits.cycled == 0, n
    assert chunks.reason == edits.reason == ""


def test_the_same_call_with_a_number_changed_is_a_cycle():
    """local-llm-benchmark's rs-10 run: the same probe program written and run as /tmp/probe5.rs, probe6.rs, on to
    probe990.rs, 1,432 shell calls in 120 minutes, every one different and working."""
    watch = loops.Loops(HarnessConfig())
    for n in range(5, 1000):
        program = f"fn main() {{ let fee = ({n} * 30 + 5_000) / 10_000; println!(\"{{fee}}\"); }}"
        watch.note("sandbox_shell", {"command": f"cat > /tmp/probe{n}.rs <<'EOF'\n{program}\nEOF\n"
                                                f"rustc -O -o /tmp/probe{n} /tmp/probe{n}.rs && /tmp/probe{n}",
                                     "timeout": 60 + n}, _ok())
        if watch.reason:
            break
    assert watch.reason.startswith("going round in a cycle: 3 times") and n < 5 + 160
    assert loops.same_call("read", {"path": "a1.rs", "offset": 10}) == loops.same_call("read", {"path": "a22.rs",
                                                                                                "offset": 90})
    assert loops.same_call("read", {"path": "a.rs", "offset": True}) != loops.same_call("read", {"path": "a.rs",
                                                                                                 "offset": 1})
    assert loops.same_call("read", {"path": "a.rs"}) != loops.same_call("read", {"path": "b.rs"})


def test_cycles_can_be_turned_off():
    watch = loops.Loops(HarnessConfig(cycle_window=0))
    for _ in range(500):
        watch.note("shell", {"command": "kubectl get pods"}, _ok())
        assert watch.cycled == 0
    assert watch.reason == ""


def test_the_model_is_told_of_a_cycle_then_stopped(tmp_path, origin, monkeypatch, capsys):
    cycle = [{"tool": "shell", "args": {"command": f"echo {step}"}} for step in ("snapshot", "click", "fill")]
    server, requests = fake_llama.serve(cycle * 10 + [{"text": "done"}])
    monkeypatch.setenv("HARNESS_CYCLE_WINDOW", "6")
    monkeypatch.setenv("HARNESS_CYCLE_STOP", "2")
    monkeypatch.setenv("HARNESS_CYCLE_RATIO", "0.8")
    try:
        work = tmp_path / "work"
        git(tmp_path, "clone", "-q", str(origin), str(work))
        cli.main(["--provider", "llamacpp", "--base-url", f"http://127.0.0.1:{server.server_port}",
                  "--repo", str(work), "start", "t1", "--task", "Sign up."])
        result = _result(capsys.readouterr().out)
    finally:
        server.shutdown()
    told = [i for i, request in enumerate(requests) if "going round in a cycle" in json.dumps(request)]
    assert told and told[0] == 8  # the eighth call completed the first: its result, in the request after it
    assert "Of your last 6 tool calls, 5 repeated calls you had already made" in json.dumps(requests[8])
    assert result["state"] == "paused" and result["said"]["loop"].startswith("going round in a cycle: 2 times")
    assert result["metrics"]["cycles"] == 2 and len(requests) == 14
    # Paused, though 14 calls recorded nothing: the harness stopped it, so the send-back to record (which once
    # refused this pause, leaving the burst "none") is not for it.
    assert "Stopped in a loop: going round in a cycle" in (work / "docs" / "tasks" / "t1.md").read_text()
