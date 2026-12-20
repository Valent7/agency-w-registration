"""Throttle only a Telegram session that Telegram has already rejected."""
import hashlib
import threading
import time
from collections.abc import Callable


class AuthPause:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._until: dict[int, tuple[bytes, float]] = {}

    def reject(self, owner: int, session: str) -> None:
        with self._lock:
            self._until[owner] = (hashlib.sha256(session.encode()).digest(), self._clock() + 1800)

    def blocked(self, owner: int, session: str) -> bool:
        with self._lock:
            previous = self._until.get(owner)
            if previous is None:
                return False
            digest, until = previous
            # A new credential is always eligible on the very next worker cycle.
            if self._clock() >= until or digest != hashlib.sha256(session.encode()).digest():
                self._until.pop(owner, None)
                return False
            return True
