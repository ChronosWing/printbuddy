"""Keep slot bindings stable while print filament usage is being reported.

Usage reporting resolves some spools from the live slot bindings. A provider
takes a hold before a finished print state becomes visible; binding writers are
rejected (or wait) until the hold is released. State is in memory only, so a
restart clears it together with the completion work it protected.

This coordinates a single process, like the existing assignment locks. The
provider may take holds from its MQTT thread.
"""

import asyncio
import threading
from collections import Counter
from contextlib import asynccontextmanager, contextmanager

from fastapi import HTTPException

FINALIZING_MESSAGE = "Finalizing the previous print's filament usage. Please try again shortly."
_POLL_SECONDS = 0.05


class CompletionInProgress(HTTPException):
    def __init__(self) -> None:
        super().__init__(status_code=409, detail=FINALIZING_MESSAGE)


class CompletionHold:
    def __init__(self, guard: "CompletionGuard", printer_id: int) -> None:
        self._guard = guard
        self.printer_id = printer_id

    def release(self) -> None:
        """Safe to call more than once and from any thread."""
        self._guard._release(self)

    def abort(self) -> None:
        """Release after a rolled-back state.

        Requests that began earlier may have read that state, so their writes
        are rejected until they are made again against the current one.
        """
        self._guard._release(self, invalidate=True)


class CompletionGuard:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._holds: set[CompletionHold] = set()
        self._sequence = 0
        self._last_hold: dict[int, int] = {}
        # Keyed by printer ID. None counts writers that can affect any printer.
        self._writers: Counter[int | None] = Counter()

    def hold(self, printer_id: int) -> CompletionHold:
        held = CompletionHold(self, printer_id)
        with self._lock:
            self._sequence += 1
            self._last_hold[printer_id] = self._sequence
            self._holds.add(held)
        return held

    def _release(self, held: CompletionHold, *, invalidate: bool = False) -> None:
        with self._lock:
            if invalidate and held in self._holds:
                self._sequence += 1
                self._last_hold[held.printer_id] = self._sequence
            self._holds.discard(held)

    def is_active(self, printer_id: int) -> bool:
        with self._lock:
            return any(held.printer_id == printer_id for held in self._holds)

    def mark(self) -> int:
        """Remember when a request started, for use as ``writing(since=...)``."""
        with self._lock:
            return self._sequence

    @contextmanager
    def writing(self, *printer_ids: int | None, since: int | None = None):
        """Guard a binding write. Pass None when the write can affect any printer.

        Raises if a completion is pending, or one began after ``since``.
        """
        with self._lock:
            every = None in printer_ids
            active = {held.printer_id for held in self._holds}
            if active if every else active.intersection(printer_ids):
                raise CompletionInProgress
            if since is not None:
                relevant = self._last_hold if every else printer_ids
                if any(self._last_hold.get(printer_id, 0) > since for printer_id in relevant):
                    raise CompletionInProgress
            self._writers.update(printer_ids)
        try:
            yield
        finally:
            with self._lock:
                self._writers.subtract(printer_ids)

    @asynccontextmanager
    async def writing_when_idle(self, printer_id: int):
        """Like ``writing``, but wait for completion work instead of rejecting."""
        while True:
            writer = self.writing(printer_id)
            try:
                writer.__enter__()
                break
            except CompletionInProgress:
                await asyncio.sleep(_POLL_SECONDS)
        try:
            yield
        finally:
            writer.__exit__(None, None, None)

    async def wait_for_writers(self, printer_id: int) -> None:
        """Let writes accepted before the hold finish before usage is resolved."""
        while True:
            with self._lock:
                if not self._writers[printer_id] and not self._writers[None]:
                    return
            await asyncio.sleep(_POLL_SECONDS)


completion_guard = CompletionGuard()


async def guard_printer_binding_write(printer_id: int):
    """Route dependency for a request that rewrites one printer's bindings."""
    with completion_guard.writing(printer_id):
        yield


async def guard_binding_write():
    """Route dependency for a request that can affect any printer's usage."""
    with completion_guard.writing(None):
        yield
