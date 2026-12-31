"""Reads of the bursts' and runs' output for a page or the API, which may be on storage that stops answering.

The output is on the volume the harness's state is on, often a network filesystem shared by several machines. There a
read can hang for as long as the storage does, and nothing in Python can end it. So each is done in a thread of its
own and waited for a few seconds. A file has at most one read under way: while it hangs, the others wait on that one,
so asking again and again (a page polls) doesn't use up the server's threads.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Hashable
from typing import Any

WAIT = 5.0  # seconds a read gets
UNANSWERED = ("The output can't be read right now: the storage it is on isn't answering. "
              "The run itself may be going on as usual.")


class Unanswered(Exception):
    """The storage did not answer in time."""

    def __init__(self) -> None:
        super().__init__(UNANSWERED)


class _Read:
    def __init__(self) -> None:
        self.started = time.monotonic()
        self.done = threading.Event()
        self.value: Any = None
        self.error: Exception | None = None


class Reads:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._under_way: dict[Hashable, _Read] = {}

    def read(self, key: Hashable, get: Callable[[], Any]) -> Any:
        """What get() gives, or its error; Unanswered when it, or the same key's read already under way, has taken
        WAIT seconds."""
        with self._lock:
            read = self._under_way.get(key)
            if read is None:
                read = self._under_way[key] = _Read()
                threading.Thread(target=self._run, args=(key, get, read), name="output-read", daemon=True).start()
        if not read.done.wait(max(0.0, read.started + WAIT - time.monotonic())):
            raise Unanswered
        if read.error is not None:
            raise read.error
        return read.value

    def _run(self, key: Hashable, get: Callable[[], Any], read: _Read) -> None:
        try:
            read.value = get()
        except Exception as err:  # noqa: BLE001 -- the asker's to handle
            read.error = err
        finally:
            with self._lock:
                self._under_way.pop(key, None)
            read.done.set()


READS = Reads()  # the process's: a file is the same one whoever asks


def shown(key: Hashable, get: Callable[[], str | None]) -> dict[str, str | None]:
    """An output as the API gives it: `output`, and `output_error`, why there is none now (else None)."""
    try:
        return {"output": READS.read(key, get), "output_error": None}
    except Unanswered as err:
        return {"output": None, "output_error": str(err)}
