from __future__ import annotations

import threading
import time
from dataclasses import dataclass


@dataclass
class OTPEntry:
    code_hash: str
    expires_at: float
    attempts: int = 0
    resend_count: int = 0
    last_resend_at: float = 0.0


class InMemoryOTPStore:
    def __init__(self, cleanup_interval: float = 60.0) -> None:
        self._lock = threading.Lock()
        self._store: dict[str, OTPEntry] = {}
        self._cleanup_interval = cleanup_interval
        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._evict_loop, daemon=True, name="otp-evict")
        self._thread.start()

    def store(self, email: str, code_hash: str, expires_at: float) -> None:
        key = email.lower().strip()
        with self._lock:
            self._store[key] = OTPEntry(code_hash=code_hash, expires_at=expires_at)

    def get(self, email: str) -> OTPEntry | None:
        key = email.lower().strip()
        with self._lock:
            entry = self._store.get(key)
            if entry and entry.expires_at < time.time():
                del self._store[key]
                return None
            return entry

    def increment_attempts(self, email: str) -> int:
        key = email.lower().strip()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return 0
            entry.attempts += 1
            return entry.attempts

    def update_resend(self, email: str) -> None:
        key = email.lower().strip()
        with self._lock:
            entry = self._store.get(key)
            if entry is not None:
                entry.resend_count += 1
                entry.last_resend_at = time.time()

    def get_last_resend_time(self, email: str) -> float:
        key = email.lower().strip()
        with self._lock:
            entry = self._store.get(key)
            return entry.last_resend_at if entry else 0.0

    def delete(self, email: str) -> None:
        key = email.lower().strip()
        with self._lock:
            self._store.pop(key, None)

    def stop(self) -> None:
        self._stop_event.set()

    def _evict_loop(self) -> None:
        while not self._stop_event.wait(self._cleanup_interval):
            now = time.time()
            with self._lock:
                expired = [k for k, v in self._store.items() if v.expires_at < now]
                for k in expired:
                    del self._store[k]
