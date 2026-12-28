"""Keep claude-remote sessions up: every INTERVAL seconds, one whose pod was replaced (its node restarted, or the pod
was moved) is started again, as the page's Start button would. Its workspace outlived the pod, so it carries on,
and Claude Code brings back its conversations if that is within about four hours.

Only these sessions, which are used from the Claude app, where there is nothing to press. The others are started
from the page they are opened from. A session that was stopped stays stopped.
"""

from __future__ import annotations

import sys
import threading
import time

from harness import cluster_session, remote_session

from .backend import ClusterBackend, SpecError

INTERVAL = 60
# A start that failed is tried again after this long, not at every look.
RETRY = 600


class Keeper:
    def __init__(self, backend: ClusterBackend, interval: int = INTERVAL) -> None:
        self.backend, self.interval = backend, interval
        self.tried: dict[str, float] = {}

    def once(self) -> list[str]:
        """Look once; what was started, or could not be looked at, a line each."""
        said = []
        for session in self.backend.sessions():
            name = session["name"]
            if session["agent"] != remote_session.AGENT or session["status"] != "running":
                continue
            if time.monotonic() - self.tried.get(name, -RETRY) < RETRY:
                continue
            try:
                if why := cluster_session.lost(self.backend.base, name):
                    self.tried[name] = time.monotonic()
                    self.backend.start(name)
                    said.append(f"{name}: {why}; starting it again")
            except (SpecError, RuntimeError) as err:
                said.append(f"{name}: {err}")
        return said

    def start(self) -> None:
        def loop() -> None:
            while True:
                time.sleep(self.interval)
                try:
                    for line in self.once():
                        print(f"sessions: {line}", file=sys.stderr, flush=True)
                except Exception as err:  # noqa: BLE001 -- the next look tries again
                    print(f"sessions: {type(err).__name__}: {err}", file=sys.stderr, flush=True)

        threading.Thread(target=loop, name="session-keeper", daemon=True).start()
