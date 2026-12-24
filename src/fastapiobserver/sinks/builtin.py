from __future__ import annotations

import logging
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from logging.handlers import RotatingFileHandler


class StdoutSink:
    """Writes JSON logs to stdout (always enabled)."""

    @property
    def name(self) -> str:
        return "stdout"

    def create_handler(self, formatter: logging.Formatter) -> logging.Handler:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(formatter)
        return handler


if sys.platform == "win32":
    # It can't rename a file that another process has open, so processes can't share one.
    _LogFileHandler = RotatingFileHandler
else:
    import fcntl

    @contextmanager
    def _file_lock(path: str) -> Iterator[None]:
        """Let one process at a time run the block, where the file system supports locks."""
        # Opened again, since workers forked from one process share the log's own stream,
        # and with it any lock taken on that.
        with open(path, "ab") as file:
            with suppress(OSError):  # some network mounts have no locks
                fcntl.flock(file, fcntl.LOCK_EX)
            try:
                yield
            finally:
                # Closing the file isn't enough: a child forked meanwhile has it open too.
                with suppress(OSError):
                    fcntl.flock(file, fcntl.LOCK_UN)

    class _LogFileHandler(RotatingFileHandler):
        """A rotating file that several worker processes can write to.

        Each process has the file open itself, so once one of them has rotated it, the
        others are writing to a backup. They reopen the log file then. The base class would
        rotate it again instead, once per process, and so delete backups long before their
        time.
        """

        def shouldRollover(self, record: logging.LogRecord) -> int:
            self._leave_rotated_file()
            return super().shouldRollover(record)

        def doRollover(self) -> None:
            with _file_lock(self.baseFilename):
                # Another process may have rotated the file while this one waited.
                if not self._leave_rotated_file():
                    super().doRollover()

        def _leave_rotated_file(self) -> bool:
            """Close the stream if its file is no longer the log file. The base class reopens it."""
            if self.stream is None:
                return False
            try:
                current = os.stat(self.baseFilename)
                if os.path.samestat(current, os.fstat(self.stream.fileno())):
                    return False
            except FileNotFoundError:
                pass  # renamed by a process that has yet to open the new one
            self.stream.close()
            self.stream = None
            return True


class RotatingFileSink:
    """Writes JSON logs to a rotating file. Outside Windows, worker processes can share it.

    Parameters match ``logging.handlers.RotatingFileHandler``.
    """

    def __init__(
        self,
        log_dir: str,
        filename: str = "app.log",
        max_bytes: int = 10 * 1024 * 1024,
        backup_count: int = 5,
    ) -> None:
        self._log_dir = log_dir
        self._filename = filename
        self._max_bytes = max_bytes
        self._backup_count = backup_count

    @property
    def name(self) -> str:
        return "rotating_file"

    def create_handler(self, formatter: logging.Formatter) -> logging.Handler:
        os.makedirs(self._log_dir, exist_ok=True)
        filepath = os.path.join(self._log_dir, self._filename)
        handler = _LogFileHandler(
            filepath,
            maxBytes=self._max_bytes,
            backupCount=self._backup_count,
            encoding="utf-8",
        )
        handler.setFormatter(formatter)
        return handler


__all__ = ["StdoutSink", "RotatingFileSink"]
