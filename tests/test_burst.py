"""orchestrator.burst: a burst's output to its file and stdout, its status, and its signals passed on once."""

import io
import os
import re
import signal
import subprocess
import sys
import time

from orchestrator import burst

# Counts the SIGINTs it gets until told to stop (a file appears), or until a second one, then says how many.
CHILD = r'''
import os, signal, sys, time
got = []
signal.signal(signal.SIGINT, lambda *_: got.append(1))
print("ready", flush=True)
end = time.monotonic() + 10
while time.monotonic() < end and not os.path.exists(sys.argv[1]) and len(got) < 2:
    time.sleep(0.02)
time.sleep(0.2)  # a SIGINT passed on late would still be counted
print(f"interrupted {len(got)} time(s)", flush=True)
sys.exit(130 if got else 0)
'''

# Waits for a tool of its own (as the harness waits for a `kubectl exec`), which only a SIGINT for the group ends.
WAITS_FOR_A_TOOL = r'''
import signal, subprocess, sys
signal.signal(signal.SIGINT, lambda *_: None)
tool = subprocess.Popen([sys.executable, "-c", "import time; print('ready', flush=True); time.sleep(20)"])
print(f"the tool ended with {tool.wait()}", flush=True)
'''


def _burst(tmp_path, *command, **kwargs):
    return subprocess.Popen([sys.executable, "-m", "orchestrator.burst", str(tmp_path / "output"), "--", *command],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True, **kwargs)


def _ready(burst):
    assert burst.stdout.readline() == b"ready\n"


def test_the_output_goes_to_the_file_and_stdout_and_the_status_is_the_harness_s(tmp_path):
    (tmp_path / "output").write_text("=== burst 1 ===\n")
    burst = _burst(tmp_path, sys.executable, "-c",
                   "import sys; print('working', flush=True); print('oops', file=sys.stderr); sys.exit(3)")
    out, err = burst.communicate(timeout=30)
    assert burst.returncode == 3 and out == b"working\noops\n" and not err
    written = (tmp_path / "output").read_text()
    assert re.fullmatch(r"=== burst 1 ===\n\d{4}-\d\d-\d\d \d\d:\d\d:\d\d working\n\d\d:\d\d:\d\d oops\n", written)


def test_each_line_in_the_file_starts_with_its_time_but_the_harness_s_own_lines_do_not():
    file = io.BytesIO()
    log = burst.Stamped(file)
    for chunk in (b"one\ntw", b"o\nHARN", b"ESS_RESULT {}\n", b"HARNESS", b"_SANDBOX {}\nHA", b"! not one\n", b"end"):
        log.write(chunk)
    log.close()
    lines = file.getvalue().decode().splitlines()
    assert lines[2:4] == ["HARNESS_RESULT {}", "HARNESS_SANDBOX {}"]
    stamped = [lines[0], lines[1], lines[4], lines[5]]
    assert [line.split(" ")[-1] for line in stamped] == ["one", "two", "one", "end"]
    assert re.match(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d one$", lines[0])
    assert all(re.match(r"\d\d:\d\d:\d\d (two|HA! not one|end)$", line) for line in lines[1:2] + lines[4:])


def test_a_line_that_arrives_in_parts_is_stamped_once():
    file = io.BytesIO()
    log = burst.Stamped(file)
    log.write(b"wor")
    assert re.fullmatch(rb"\S+ \S+ wor", file.getvalue())  # not held back: it cannot be a HARNESS_ line
    log.write(b"king\n")
    log.close()
    assert file.getvalue().endswith(b" working\n") and file.getvalue().count(b":") == 2


def test_a_sigterm_reaches_the_harness_as_one_sigint(tmp_path):
    burst = _burst(tmp_path, sys.executable, "-c", CHILD, str(tmp_path / "stop"))
    _ready(burst)
    burst.send_signal(signal.SIGTERM)  # as Kubernetes does: to the pod's first process alone
    out, _ = burst.communicate(timeout=30)
    assert burst.returncode == 130 and b"interrupted 1 time(s)" in out



def test_a_sigterm_reaches_a_tool_the_harness_is_running_too(tmp_path):
    burst = _burst(tmp_path, sys.executable, "-c", WAITS_FOR_A_TOOL)
    _ready(burst)
    burst.send_signal(signal.SIGTERM)
    out, _ = burst.communicate(timeout=15)  # not the tool's 20s, nor the pod's grace
    assert b"the tool ended with -2" in out  # its SIGINT: KeyboardInterrupt


def test_a_sigint_for_the_group_reaches_the_harness_once_not_twice(tmp_path):
    burst = _burst(tmp_path, sys.executable, "-c", CHILD, str(tmp_path / "stop"))
    _ready(burst)
    os.killpg(burst.pid, signal.SIGINT)  # as Stop does, and Ctrl-C
    time.sleep(0.3)
    (tmp_path / "stop").touch()
    out, _ = burst.communicate(timeout=30)
    assert burst.returncode == 130 and b"interrupted 1 time(s)" in out


def test_a_harness_that_cannot_start_is_told_in_the_file(tmp_path):
    burst = _burst(tmp_path, str(tmp_path / "no-such-program"))
    burst.communicate(timeout=30)
    assert burst.returncode == 127 and "could not start the burst" in (tmp_path / "output").read_text()
