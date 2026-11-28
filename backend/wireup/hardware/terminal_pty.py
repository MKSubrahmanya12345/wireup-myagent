"""Local interactive PTY shell sessions for the WireUp terminal dock.

Each session spawns a real ``bash`` (login shell) in the project root, so
``wireup-files``, ``android-files``, and ``website-files`` are all visible
together as one ecosystem.
"""

from __future__ import annotations

import os
import pty
import select
import subprocess
import threading
import time
import uuid
from typing import Any


class PtySession:
    def __init__(self, cwd: str):
        self.id = uuid.uuid4().hex
        self.cwd = cwd
        self.master, slave = pty.openpty()
        self.process = subprocess.Popen(
            ['/bin/bash', '-i'],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            cwd=cwd,
            start_new_session=True,
            close_fds=True,
        )
        os.close(slave)
        self._buffer = bytearray()
        self._lock = threading.Lock()
        self._alive = True
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _read_loop(self) -> None:
        while self._alive:
            try:
                ready, _, _ = select.select([self.master], [], [], 0.02)
            except (OSError, ValueError):
                break
            if ready:
                try:
                    data = os.read(self.master, 4096)
                except OSError:
                    data = b''
                if not data:
                    self._alive = False
                    break
                with self._lock:
                    self._buffer.extend(data)
            # reap
            if self.process.poll() is not None:
                self._alive = False
                break
        try:
            os.close(self.master)
        except OSError:
            pass

    def read(self) -> bytes:
        with self._lock:
            data = bytes(self._buffer)
            self._buffer.clear()
            return data

    def write(self, data: bytes) -> None:
        try:
            os.write(self.master, data)
        except OSError:
            self._alive = False

    def resize(self, rows: int, cols: int) -> None:
        try:
            import fcntl
            import struct
            import termios
            winsize = struct.pack('HHHH', rows, cols, 0, 0)
            fcntl.ioctl(self.master, termios.TIOCSWINSZ, winsize)
        except Exception:
            pass

    def close(self) -> None:
        self._alive = False
        try:
            self.process.terminate()
        except Exception:
            pass
        try:
            self.process.wait(timeout=2)
        except Exception:
            try:
                self.process.kill()
            except Exception:
                pass
        try:
            os.close(self.master)
        except OSError:
            pass

    @property
    def alive(self) -> bool:
        return self._alive and self.process.poll() is None

    def snapshot(self) -> dict[str, Any]:
        return {
            'session': self.id,
            'cwd': self.cwd,
            'alive': self.alive,
            'pid': self.process.pid,
        }


_SESSIONS: dict[str, PtySession] = {}
_LOCK = threading.Lock()


def create_session(cwd: str) -> PtySession:
    session = PtySession(cwd)
    with _LOCK:
        _SESSIONS[session.id] = session
    return session


def get_session(session_id: str) -> PtySession | None:
    with _LOCK:
        return _SESSIONS.get(session_id)


def drop_session(session_id: str) -> bool:
    with _LOCK:
        session = _SESSIONS.pop(session_id, None)
    if session is not None:
        session.close()
        return True
    return False


def list_sessions() -> list[str]:
    with _LOCK:
        return list(_SESSIONS.keys())
