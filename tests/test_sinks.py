import errno
import logging
import os
import shutil
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from fastapiobserver import ObservabilitySettings
from fastapiobserver.logging import flush_logging, setup_logging
from fastapiobserver.sinks import (
    RotatingFileSink,
    StdoutSink,
    build_sink_handlers,
    get_registered_sinks,
    register_sink,
    unregister_sink,
)
from tests.helpers import Collector


def test_stdout_sink() -> None:
    formatter = logging.Formatter()
    sink = StdoutSink()
    assert sink.name == "stdout"
    handler = sink.create_handler(formatter)
    assert isinstance(handler, logging.StreamHandler)
    assert handler.formatter is formatter

def test_rotating_file_sink() -> None:
    with tempfile.TemporaryDirectory() as d:
        formatter = logging.Formatter()
        sink = RotatingFileSink(log_dir=d, filename="test.log", max_bytes=100, backup_count=2)
        assert sink.name == "rotating_file"

        with closing(sink.create_handler(formatter)) as handler:
            assert isinstance(handler, logging.handlers.RotatingFileHandler)
            assert handler.formatter is formatter
            assert handler.baseFilename == os.path.join(d, "test.log")

@pytest.mark.skipif(sys.platform == "win32", reason="open files can't be renamed")
def test_processes_sharing_a_log_file_lose_no_lines_when_it_rotates(tmp_path: Path) -> None:
    # Each handler opens the file itself, as the one in each worker process does.
    sink = RotatingFileSink(str(tmp_path), max_bytes=1000, backup_count=1000)
    handlers = [sink.create_handler(logging.Formatter()) for _ in range(4)]
    errors: list[logging.LogRecord] = []

    def write_lines(handler: logging.Handler) -> None:
        handler.handleError = errors.append  # type: ignore[method-assign]
        for _ in range(300):
            handler.emit(logging.makeLogRecord({"msg": "x" * 99}))
        handler.close()

    with ThreadPoolExecutor() as pool:
        list(pool.map(write_lines, handlers))

    files = [path.read_text() for path in tmp_path.iterdir()]
    assert errors == []
    assert "".join(files).count("\n") == 1200
    # A file that rotates once per process leaves some with only a line or two.
    assert len(files) < 150


def test_a_log_file_rotates_on_a_file_system_without_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fcntl = pytest.importorskip("fcntl")

    def no_locks(*args: Any) -> None:
        raise OSError(errno.ENOLCK, os.strerror(errno.ENOLCK))

    monkeypatch.setattr(fcntl, "flock", no_locks)
    sink = RotatingFileSink(str(tmp_path), max_bytes=1000, backup_count=1000)
    with closing(sink.create_handler(logging.Formatter())) as handler:
        for _ in range(100):
            handler.emit(logging.makeLogRecord({"msg": "x" * 99}))

    files = [path.read_text() for path in tmp_path.iterdir()]
    assert "".join(files).count("\n") == 100
    assert len(files) > 1


def test_a_child_forked_during_a_rotation_does_not_keep_the_file_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fcntl = pytest.importorskip("fcntl")
    flock = fcntl.flock
    inherited: list[int] = []

    def lock_and_fork(file: Any, operation: int) -> None:
        flock(file, operation)
        if operation == fcntl.LOCK_EX:
            inherited.append(os.dup(file.fileno()))  # what a forked child would have

    monkeypatch.setattr(fcntl, "flock", lock_and_fork)
    sink = RotatingFileSink(str(tmp_path), max_bytes=1000, backup_count=1000)
    with closing(sink.create_handler(logging.Formatter())) as handler:
        for _ in range(11):
            handler.emit(logging.makeLogRecord({"msg": "x" * 99}))

    assert len(inherited) == 1
    try:
        with open(tmp_path / "app.log.1") as rotated:
            flock(rotated, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises if it is still locked
    finally:
        os.close(inherited[0])


def test_a_log_folder_that_was_removed_is_written_to_again_once_it_is_back(tmp_path: Path) -> None:
    folder = tmp_path / "logs"
    with closing(RotatingFileSink(str(folder)).create_handler(logging.Formatter())) as handler:
        errors: list[logging.LogRecord] = []
        handler.handleError = errors.append  # type: ignore[method-assign]
        shutil.rmtree(folder)
        handler.emit(logging.makeLogRecord({"msg": "lost"}))
        folder.mkdir()
        handler.emit(logging.makeLogRecord({"msg": "kept"}))

    assert len(errors) == 1
    assert (folder / "app.log").read_text() == "kept\n"


def test_sink_registry_is_keyed_by_name() -> None:
    sink = StdoutSink()
    register_sink(sink)
    register_sink(StdoutSink())

    assert list(get_registered_sinks()) == ["stdout"]
    unregister_sink("stdout")
    assert get_registered_sinks() == {}


def test_a_registered_sink_can_read_everything_a_record_holds() -> None:
    collector = Collector()

    class Sink:
        name = "tests"

        def create_handler(self, formatter: logging.Formatter) -> logging.Handler:
            return collector

    register_sink(Sink())
    setup_logging(ObservabilitySettings())
    logging.getLogger("tests").info("paid", extra={"order": {"id": 1}})
    assert flush_logging()

    [record] = collector.records
    assert record.order == {"id": 1}  # type: ignore[attr-defined]


def test_build_sink_handlers_adds_registered_sinks_to_the_configured_ones(tmp_path) -> None:
    formatter = logging.Formatter()
    settings = ObservabilitySettings(app_name="app", service="svc", environment="env")

    [(handler, name)] = build_sink_handlers(settings, formatter)
    assert isinstance(handler, logging.StreamHandler)
    assert name == "stdout"

    register_sink(StdoutSink())
    assert [n for _, n in build_sink_handlers(settings, formatter)] == ["stdout", "stdout"]

    with_files = ObservabilitySettings(app_name="app", service="svc", log_dir=str(tmp_path))
    handlers = build_sink_handlers(with_files, formatter)
    try:
        assert "rotating_file" in [n for _, n in handlers]
    finally:
        for handler, _ in handlers:
            handler.close()


def test_retired_settings_are_reported_with_their_replacements(
    monkeypatch: Any, caplog: Any
) -> None:
    from fastapi import FastAPI

    from fastapiobserver import install_observability

    monkeypatch.setenv("OBS_LOG_SINKS", "acme")
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("METRICS_ENABLED", "true")
    monkeypatch.setenv("OBS_METRICS_ENABLED", "true")  # replacement set: not reported
    with caplog.at_level(logging.WARNING, logger="fastapiobserver.fastapi"):
        install_observability(FastAPI(), ObservabilitySettings(), metrics_enabled=False)

    [record] = [r for r in caplog.records if r.getMessage() == "observability.settings_retired"]
    assert record.event["replacements"] == {
        "OBS_LOG_SINKS": "register_sink() in code",
        "LOG_LEVEL": "OBS_LOG_LEVEL",
    }
