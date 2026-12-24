"""Behaviour across real processes: a fork, and Prometheus multiprocess workers.

Each scenario runs in a fresh interpreter, so forking never touches pytest's
own threads and prometheus_client picks its multiprocess mode at import time.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.helpers import subprocess_env


def _run(script: str, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script)],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, **(env or {})},
        check=True,
    )
    return result.stdout


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork()")
def test_a_forked_child_keeps_logging_and_does_not_repeat_the_parents_lines() -> None:
    stdout = _run(
        """
        import logging, os
        from fastapiobserver import ObservabilitySettings, setup_logging
        from fastapiobserver.logging import flush_logging

        setup_logging(ObservabilitySettings())
        log = logging.getLogger("fork-test")
        log.info("before fork")
        pid = os.fork()
        if pid == 0:
            log.info("in child")
            flush_logging()
            os._exit(0)
        os.waitpid(pid, 0)
        log.info("in parent")
        flush_logging()
        """
    )

    messages = [json.loads(line)["message"] for line in stdout.splitlines() if line.startswith("{")]
    assert sorted(messages) == ["before fork", "in child", "in parent"]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork()")
def test_a_child_forked_while_the_output_is_stuck_can_still_log() -> None:
    # The parent's listener waits for a full pipe, and so holds the lock of its stream.
    _run(
        """
        import logging, os, sys
        from fastapiobserver import ObservabilitySettings, setup_logging
        from fastapiobserver.logging import flush_logging

        read, write = os.pipe()
        sys.stdout = open(write, "w")
        setup_logging(ObservabilitySettings())
        log = logging.getLogger("fork-test")
        log.info("large", extra={"event": {"data": "x" * 500_000}})
        os.read(read, 1)  # returns once the listener is writing, which it can't finish
        pid = os.fork()
        if pid == 0:
            log.info("in child")
            flush_logging(20)
            os._exit(0)
        output = b""
        while b"in child" not in output:
            output += os.read(read, 65536)  # the 60 s limit of this test ends a silent child
        os._exit(0)
        """
    )


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork()")
def test_lines_of_a_forked_multiprocessing_child_are_written_before_it_exits() -> None:
    stdout = _run(
        """
        import logging, multiprocessing
        from fastapiobserver import ObservabilitySettings, setup_logging

        setup_logging(ObservabilitySettings())
        log = logging.getLogger("fork-test")
        def work(name):
            log.info(name)
            if name == "child":
                nested = multiprocessing.get_context("fork").Process(target=work, args=("nested",))
                nested.start()
                nested.join()
        child = multiprocessing.get_context("fork").Process(target=work, args=("child",))
        child.start()
        child.join()
        """
    )
    messages = [json.loads(line)["message"] for line in stdout.splitlines()]
    assert sorted(messages) == ["child", "nested"]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork()")
def test_lines_of_a_multiprocessing_child_that_sets_up_logging_itself_are_written() -> None:
    stdout = _run(
        """
        import logging, multiprocessing
        from fastapiobserver import ObservabilitySettings, setup_logging

        def work():
            for _ in range(2):  # a pool's worker does so for each of its tasks
                setup_logging(ObservabilitySettings())
                logging.getLogger("fork-test").info("child")
        child = multiprocessing.get_context("fork").Process(target=work)
        child.start()
        child.join()
        """
    )
    assert [json.loads(line)["message"] for line in stdout.splitlines()] == ["child", "child"]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork()")
def test_lines_of_a_forkserver_child_whose_module_sets_up_logging_are_written(
    tmp_path: Path,
) -> None:
    (tmp_path / "work.py").write_text(textwrap.dedent(
        """
        import logging
        from fastapiobserver import ObservabilitySettings, setup_logging

        setup_logging(ObservabilitySettings())
        def run():
            logging.getLogger("fork-test").info("child")
        """
    ))
    (tmp_path / "main.py").write_text(textwrap.dedent(
        """
        import multiprocessing, work

        if __name__ == "__main__":
            child = multiprocessing.get_context("forkserver").Process(target=work.run)
            child.start()
            child.join()
        """
    ))
    stdout = subprocess.run(
        [sys.executable, tmp_path / "main.py"],
        capture_output=True, text=True, timeout=60, env=subprocess_env(), check=True,
    ).stdout
    assert [json.loads(line)["message"] for line in stdout.splitlines()] == ["child"]


@pytest.mark.skipif(
    not hasattr(os, "fork") or sys.version_info >= (3, 12),
    reason="needs os.fork() during shutdown, which Python 3.12 refuses",
)
def test_a_child_forked_by_an_exit_handler_can_log_from_its_threads() -> None:
    stdout = _run(
        """
        import atexit, logging, os, signal, threading
        from fastapiobserver import ObservabilitySettings, setup_logging

        def fork():
            pid = os.fork()
            if pid == 0:
                signal.alarm(10)
                thread = threading.Thread(target=log.info, args=("thread",))
                thread.start()
                thread.join()
                os._exit(0)
            assert os.waitpid(pid, 0)[1] == 0
        atexit.register(fork)
        log = logging.getLogger("fork-test")
        setup_logging(ObservabilitySettings())
        """
    )
    assert [json.loads(line)["message"] for line in stdout.splitlines()] == ["thread"]


def test_lines_of_exit_handlers_registered_before_the_setup_are_written() -> None:
    stdout = _run(
        """
        import atexit, logging
        from fastapiobserver import ObservabilitySettings, setup_logging
        from fastapiobserver.logging import flush_logging, shutdown_logging

        log = logging.getLogger("exit-test")
        def clean_up():
            log.info("cleaning up", extra={"event": {"password": "S3CRET"}})
            log.info("flushed: %s", flush_logging(0))  # nothing to wait for
            shutdown_logging()
        atexit.register(clean_up)
        setup_logging(ObservabilitySettings())
        log.info("done")
        """
    )
    lines = [json.loads(line) for line in stdout.splitlines()]
    assert [line["message"] for line in lines] == ["done", "cleaning up", "flushed: True"]
    assert lines[1]["event"] == {"password": "***"}


def test_a_blank_multiprocess_folder_counts_as_unset(tmp_path: Path) -> None:
    pytest.importorskip("prometheus_client")
    _run(
        f"""
        import os
        os.chdir({str(tmp_path)!r})
        from fastapiobserver.metrics import build_metrics_backend

        backend = build_metrics_backend(True, service="svc", environment="test")
        backend.observe(method="GET", path="/orders", status_code=200, duration_seconds=0.01)
        """,
        env={"PROMETHEUS_MULTIPROC_DIR": ""},
    )
    assert list(tmp_path.iterdir()) == []


def test_multiprocess_workers_are_summed_at_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("prometheus_client")
    from fastapiobserver.metrics.prometheus import mount_metrics_endpoint

    worker = """
        import os
        from prometheus_client.multiprocess import mark_process_dead
        from fastapiobserver.metrics import build_metrics_backend

        backend = build_metrics_backend(True, service="svc", environment="test")
        for _ in range(5):
            backend.observe(method="GET", path="/orders", status_code=200, duration_seconds=0.01)
        mark_process_dead(os.getpid())
        """
    for _ in range(2):
        _run(worker, env={"PROMETHEUS_MULTIPROC_DIR": str(tmp_path)})

    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))
    app = FastAPI()
    mount_metrics_endpoint(app)
    body = TestClient(app).get("/metrics").text
    filtered = TestClient(app).get("/metrics", params={"name[]": "http_requests_total"}).text

    [line] = [
        line
        for line in body.splitlines()
        if line.startswith("http_requests_total{") and 'path="/orders"' in line
    ]
    assert float(line.rsplit(" ", 1)[1]) == 10.0
    [histogram] = [line for line in body.splitlines()
                   if line.startswith("http_request_duration_seconds_count{")
                   and 'path="/orders"' in line]
    assert float(histogram.rsplit(" ", 1)[1]) == 10.0
    assert line in filtered
    assert histogram not in filtered


@pytest.mark.skipif(sys.platform == "win32", reason="can't tell there if a worker still runs")
def test_running_workers_are_added_up_and_a_killed_one_is_left_out(tmp_path: Path) -> None:
    pytest.importorskip("prometheus_client")
    script = """
        import json, sys
        from fastapi import FastAPI, WebSocket
        from fastapi.testclient import TestClient
        from fastapiobserver import ObservabilitySettings, install_observability

        app = FastAPI()

        @app.websocket("/chat")
        async def chat(websocket: WebSocket):
            await websocket.accept()
            await websocket.receive_text()

        install_observability(
            app, ObservabilitySettings(log_queue_max_size=100), metrics_enabled=True
        )
        with TestClient(app) as client, client.websocket_connect("/chat"):
            for _ in sys.stdin:
                print("metrics", json.dumps(client.get("/metrics").text), flush=True)
        """

    def scrape(worker: subprocess.Popen[str]) -> dict[str, float]:
        assert worker.stdin and worker.stdout
        print(file=worker.stdin, flush=True)
        [exposed] = [next(line for line in worker.stdout if line.startswith("metrics "))]
        lines = json.loads(exposed.removeprefix("metrics ")).splitlines()
        samples = (line.rsplit(" ", 1) for line in lines if not line.startswith("#"))
        return {series: float(value) for series, value in samples}

    workers = [
        subprocess.Popen(
            [sys.executable, "-c", textwrap.dedent(script)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env={**os.environ, "PROMETHEUS_MULTIPROC_DIR": str(tmp_path)},
        )
        for _ in range(2)
    ]
    try:
        killed, survivor = workers
        scrape(killed)  # it runs
        both = scrape(survivor)
        killed.kill()
        killed.wait()
        one = scrape(survivor)
    finally:
        for worker in workers:
            worker.kill()
            worker.communicate()

    gauges = {
        'fastapiobserver_websocket_active_sessions{route="/chat"}': 1,
        "fastapiobserver_log_queue_capacity": 100,
        "fastapiobserver_threadpool_limit": 40,
        'fastapiobserver_sink_circuit_breaker_state_info{sink="stdout",state="closed"}': 1,
        'fastapiobserver_sink_circuit_breaker_state_info{sink="stdout",state="open"}': 0,
    }
    assert {series: both[series] for series in gauges} == {s: 2 * v for s, v in gauges.items()}
    assert {series: one[series] for series in gauges} == gauges
    # What the killed worker counted did happen.
    enqueued = "fastapiobserver_log_queue_enqueued_total"
    assert one[enqueued] >= both[enqueued] > 0


def test_a_workers_metrics_stay_current_while_it_runs_and_are_complete_when_it_stops(
    tmp_path: Path,
) -> None:
    pytest.importorskip("prometheus_client")
    _run(
        """
        import threading
        import time
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from fastapiobserver import install_observability
        from fastapiobserver.logging import get_log_queue_stats
        from fastapiobserver.metrics import prometheus

        def enqueued():
            [value] = [
                sample.value
                for family in prometheus._registry_to_scrape(by_name=False).collect()
                for sample in family.samples
                if sample.name == "fastapiobserver_log_queue_enqueued_total"
            ]
            return value

        app = FastAPI()
        install_observability(app, metrics_enabled=True)
        prometheus._COPY_INTERVAL_SECONDS = 0.01
        with TestClient(app) as client:
            client.get("/")
            deadline = time.monotonic() + 20
            while enqueued() != get_log_queue_stats()["enqueued_total"]:
                assert time.monotonic() < deadline
                time.sleep(0.01)

        prometheus._COPY_INTERVAL_SECONDS = 60
        with TestClient(app) as client:  # it starts again
            client.get("/")
            assert enqueued() < get_log_queue_stats()["enqueued_total"]
        assert enqueued() == get_log_queue_stats()["enqueued_total"]
        for thread in threading.enumerate():
            if thread.name == "fastapiobserver-metrics":
                thread.join(5)  # far less than the interval
                assert not thread.is_alive()
        """,
        env={"PROMETHEUS_MULTIPROC_DIR": str(tmp_path)},
    )


def test_copied_counts_go_on_when_their_source_starts_again_or_fails(tmp_path: Path) -> None:
    pytest.importorskip("prometheus_client")
    stdout = _run(
        """
        from fastapiobserver import ObservabilitySettings, setup_logging
        from fastapiobserver.metrics import build_metrics_backend, prometheus

        setup_logging(ObservabilitySettings())
        build_metrics_backend(True)
        copier = prometheus.PrometheusMetricsBackend._POLLED_METRICS_COPIER

        def copy(value):
            readings = [("log_queue.enqueued", (), value), ("threadpool.busy", (), value)]
            prometheus.read_polled_metrics = lambda: readings
            copier.copy()

        def fail():
            raise RuntimeError("no values")

        copy(5)
        copy(5)
        copy(8)
        copy(2)  # logging was set up again, which starts its counts at zero
        prometheus.read_polled_metrics = fail
        copier.copy()  # doesn't raise
        copy(3)

        samples = {
            sample.name: sample.value
            for family in prometheus._registry_to_scrape(by_name=False).collect()
            for sample in family.samples
        }
        assert samples["fastapiobserver_log_queue_enqueued_total"] == 8 + 3
        assert samples["fastapiobserver_threadpool_busy"] == 3
        """,
        env={"PROMETHEUS_MULTIPROC_DIR": str(tmp_path)},
    )

    [failure] = [json.loads(line) for line in stdout.splitlines() if "metrics.copy.failed" in line]
    assert failure["level"] == "ERROR"
    assert failure["error"]["message"] == "no values"


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork()")
def test_child_statistics_never_touch_the_inherited_queue_mutex() -> None:
    stdout = _run(
        """
        import logging, os, signal
        from fastapiobserver import ObservabilitySettings, setup_logging
        from fastapiobserver.logging import get_log_bytes_by_route, get_log_queue_stats
        from fastapiobserver.logging import flush_logging, state, volume

        volume.start_counting()
        setup_logging(ObservabilitySettings())
        logging.getLogger("parent").warning("counted in the parent")
        flush_logging()
        assert get_log_bytes_by_route()
        old_queue = state._QUEUE_LISTENER.queue
        old_queue.mutex.acquire()
        pid = os.fork()
        if pid == 0:
            signal.signal(signal.SIGALRM, lambda *_: os._exit(42))
            signal.alarm(2)
            assert get_log_queue_stats()["queue_size"] == 0
            assert get_log_queue_stats()["enqueued_total"] == 0
            assert get_log_bytes_by_route() == {}
            logging.getLogger("child").warning("child statistics work")
            flush_logging()
            os._exit(0)
        old_queue.mutex.release()
        _, status = os.waitpid(pid, 0)
        assert os.waitstatus_to_exitcode(status) == 0
        """
    )
    assert "child statistics work" in stdout
