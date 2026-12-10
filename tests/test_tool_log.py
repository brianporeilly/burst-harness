"""tool_log: what each tool call was and how it went, a line each under Strands' `Tool #N`."""

import json
import re

from strands import Agent, tool
from strands.models.model import Model

from harness import tool_log
from harness.config import HarnessConfig


class Calls(Model):
    """Asks for the tool calls given, each in a reply of its own (a list in one reply), then says it is done."""

    def __init__(self, replies):
        self.replies = list(replies)

    def update_config(self, **kwargs):
        pass

    def get_config(self):
        return {}

    async def structured_output(self, *args, **kwargs):
        raise NotImplementedError

    async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs):
        yield {"messageStart": {"role": "assistant"}}
        if self.replies:
            calls = self.replies.pop(0)
            for n, (name, args) in enumerate(calls if isinstance(calls, list) else [calls]):
                use_id = f"t{len(self.replies)}-{n}"
                yield {"contentBlockStart": {"start": {"toolUse": {"toolUseId": use_id, "name": name}}}}
                yield {"contentBlockDelta": {"delta": {"toolUse": {"input": json.dumps(args)}}}}
                yield {"contentBlockStop": {}}
            yield {"messageStop": {"stopReason": "tool_use"}}
        else:
            yield {"contentBlockDelta": {"delta": {"text": "done"}}}
            yield {"contentBlockStop": {}}
            yield {"messageStop": {"stopReason": "end_turn"}}


@tool
def sandbox_shell(command: str) -> str:
    """Run a command."""
    if command == "boom":
        raise RuntimeError("it broke\nsecond line")
    return json.dumps({"exit_code": 1 if "fail" in command else 0, "stdout": "x" * 1500})


@tool
def sandbox_write(path: str, content: str) -> str:
    """Write a file."""
    return "written"


def _run(replies, capsys, chars=160, **agent_args):
    agent = Agent(model=Calls(replies), tools=[sandbox_shell, sandbox_write], **agent_args)
    tool_log.watch(agent, HarnessConfig(tool_log_chars=chars))
    agent("go")
    return capsys.readouterr().out


def test_each_call_shows_what_it_was_and_how_it_went_under_strands_line(capsys):
    script = "cd /workspace && python3 << 'EOF'\nimport sqlite3\nprint(1)\nEOF"
    out = _run([("sandbox_shell", {"command": script}),
                ("sandbox_write", {"path": "src/a.py", "content": "secret contents\n" * 50}),
                ("sandbox_shell", {"command": "pytest fail"}),
                ("sandbox_shell", {"command": "boom"})], capsys)
    lines = [line for line in out.splitlines() if line.strip()]
    assert lines[lines.index("Tool #1: sandbox_shell") + 1] == \
        "  #1 > cd /workspace && python3 << 'EOF' import sqlite3 print(1) EOF"
    assert "  #1 < exit 0, 1.5 kB" in lines
    assert "  #2 > src/a.py" in lines and "secret contents" not in out  # a file's path, not its contents
    assert "  #3 < exit 1, 1.5 kB" in lines
    assert "  #4 < error: it broke" in lines
    # Strands' own line is kept as it was, and no line of these matches it (local-llm-benchmark reads it).
    assert re.findall(r"^Tool #(\d+): (\S+)", out, re.M) == [
        ("1", "sandbox_shell"), ("2", "sandbox_write"), ("3", "sandbox_shell"), ("4", "sandbox_shell")]


def test_a_repeated_call_says_which_it_repeats_and_how_often(capsys):
    ls = ("sandbox_shell", {"command": "ls -la"})
    out = _run([ls, ("sandbox_shell", {"command": "pwd"}), ls, ls], capsys)
    assert "  #1 > ls -la\n" in out and "  #2 > pwd\n" in out
    assert "  #3 > ls -la  (same as #1, 2nd time)" in out and "  #4 > ls -la  (same as #1, 3rd time)" in out


def test_calls_in_one_reply_keep_their_own_numbers(capsys):
    out = _run([[("sandbox_shell", {"command": "echo a"}), ("sandbox_shell", {"command": "echo b"})]], capsys)
    assert "  #1 > echo a" in out and "  #2 > echo b" in out
    assert "  #1 < exit 0" in out and "  #2 < exit 0" in out


def test_a_long_input_is_cut_and_a_urls_credentials_masked(capsys):
    command = "git clone https://user:hunter2@example.com/repo.git && " + "echo more " * 40
    out = _run([("sandbox_shell", {"command": command})], capsys, chars=60)
    line = next(line for line in out.splitlines() if line.startswith("  #1 >"))
    assert "hunter2" not in out and "https://***@example.com" in line
    assert line.endswith("...") and len(line.removeprefix("  #1 > ")) == 60


def test_off_with_tool_log_chars_0_and_for_an_agent_that_prints_nothing(capsys):
    out = _run([("sandbox_shell", {"command": "ls"})], capsys, chars=0)
    assert "Tool #1: sandbox_shell" in out and "#1 >" not in out and "#1 <" not in out
    assert _run([("sandbox_shell", {"command": "ls"})], capsys, callback_handler=None) == ""


def test_summaries_of_other_tools():
    assert tool_log.summary({"command": "view", "path": "a.py", "view_range": [10, 20]}) == \
        "view a.py view_range=[10, 20]"
    assert tool_log.summary({"command": "str_replace", "path": "a.py", "old_str": "x", "new_str": "y"}) == \
        "str_replace a.py"
    assert tool_log.summary({"title": "Fix it", "body": "Two\nlines."}) == '{"title": "Fix it", "body": "Two\\nlines."}'
    assert tool_log.outcome({"status": "error", "content": [{"text": "\nno such file\nmore"}]}) == "error: no such file"
    assert tool_log.outcome({"status": "success", "content": [{"text": "hi"}]}) == "2 B"


def test_a_burst_logs_its_calls(tmp_path, origin, capsys):
    from harness import cli

    from . import fake_llama
    from .conftest import git

    server, _ = fake_llama.serve([{"tool": "finish_with_pr", "args": {"title": "Fix it", "body": "Fixed."}},
                                  {"text": "Done."}])
    try:
        work = tmp_path / "work"
        git(tmp_path, "clone", "-q", str(origin), str(work))
        args = ["--provider", "llamacpp", "--base-url", f"http://127.0.0.1:{server.server_port}", "--repo", str(work)]
        assert cli.main([*args, "start", "t1", "--task", "Fix it."]) == 0
        out = capsys.readouterr().out
        assert '  #1 > {"title": "Fix it", "body": "Fixed."}' in out and "  #1 < " in out
    finally:
        server.shutdown()
