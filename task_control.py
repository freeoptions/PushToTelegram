from __future__ import annotations

from threading import Event


class TaskCancelled(Exception):
    """A user requested cancellation at a safe task boundary."""


class TaskControl:
    def __init__(self) -> None:
        self._cancelled = Event()

    def cancel(self) -> None:
        self._cancelled.set()

    def raise_if_cancelled(self) -> None:
        if self._cancelled.is_set():
            raise TaskCancelled("当前抓取已中止。")

    def wait(self, seconds: float) -> None:
        self._cancelled.wait(max(0.0, seconds))
        self.raise_if_cancelled()
