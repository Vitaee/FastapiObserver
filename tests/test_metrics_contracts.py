from __future__ import annotations

import os
import re
import sys
from collections.abc import Callable
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from tests.helpers import run_python


def test_metrics_registry_contract() -> None:
    from fastapiobserver.metrics import (
        get_registered_metrics_backends,
        register_metrics_backend,
        unregister_metrics_backend,
    )

    original_backends = get_registered_metrics_backends()

    try:

        def dummy_factory(**kwargs: object) -> str:
            return "dummy"

        register_metrics_backend("dummy_test", dummy_factory)  # type: ignore[arg-type]
        current = get_registered_metrics_backends()
        assert "dummy_test" in current
        assert current["dummy_test"] is dummy_factory

        unregister_metrics_backend("dummy_test")
        current = get_registered_metrics_backends()
        assert "dummy_test" not in current

    finally:
        for name in list(get_registered_metrics_backends().keys()):
            if name not in original_backends:
                unregister_metrics_backend(name)


def test_latency_buckets_from_the_environment_reach_the_histogram() -> None:
    pytest.importorskip("prometheus_client")
    script = """
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastapiobserver import install_observability

app = FastAPI()
app.get("/orders")(lambda: [])
install_observability(app)
client = TestClient(app)
client.get("/orders")
print(client.get("/metrics").text)
"""
    result = run_python(
        script, OBS_METRICS_ENABLED="true", OBS_METRICS_LATENCY_BUCKETS_SECONDS="30,0.5"
    )

    bucket = r'^http_request_duration_seconds_bucket\{.*le="([^"]+)"'
    assert re.findall(bucket, result.stdout, re.M) == ["0.5", "30.0", "+Inf"], result.stderr


def test_metrics_registered_by_another_library_are_named_in_the_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("prometheus_client")
    from fastapiobserver.metrics import PrometheusMetricsBackend

    PrometheusMetricsBackend(service="a", environment="test")
    monkeypatch.setattr(PrometheusMetricsBackend, "_REQUEST_COUNT", None)

    with pytest.raises(RuntimeError, match="http_requests_total.*OBS_METRICS_ENABLED=false"):
        PrometheusMetricsBackend(service="b", environment="test")


def test_a_custom_backend_gets_the_latency_buckets_only_when_they_are_set() -> None:
    from fastapiobserver.metrics import (
        build_metrics_backend,
        register_metrics_backend,
        unregister_metrics_backend,
    )

    received: list[dict[str, object]] = []
    register_metrics_backend("recording", lambda **options: received.append(options))  # type: ignore[arg-type,return-value]
    try:
        build_metrics_backend(True, backend="recording")
        build_metrics_backend(True, backend="recording", latency_buckets_seconds=(0.5, 30.0))
    finally:
        unregister_metrics_backend("recording")

    unset, given = received
    assert "latency_buckets_seconds" not in unset
    assert given == {**unset, "latency_buckets_seconds": (0.5, 30.0)}


def test_a_listener_that_fails_stops_neither_the_request_nor_the_other_listeners(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapiobserver import library_metrics

    def broken(*_args: object) -> None:
        raise RuntimeError("metrics are down")

    counted: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        library_metrics, "_listeners", [broken, lambda *args: counted.append(args)]
    )

    library_metrics.report_metric("gc.pause")

    assert counted == [("gc.pause", (), 1)]


def test_metrics_collapse_dynamic_segments_contract() -> None:
    from fastapiobserver.metrics import collapse_dynamic_segments

    path1 = "/users/123e4567-e89b-12d3-a456-426614174000/profile"
    assert collapse_dynamic_segments(path1) == "/users/:id/profile"
    assert collapse_dynamic_segments("/api/v1/items/42/details") == "/api/v1/items/:id/details"
    assert collapse_dynamic_segments("/objects/0123456789abcdef012345/meta") == "/objects/:id/meta"


@pytest.mark.parametrize("path", ["/auth/2fa", "/v2beta/users", "/files/1password"])
def test_collapse_keeps_segments_that_only_start_with_digits(path: str) -> None:
    from fastapiobserver.metrics import collapse_dynamic_segments

    assert collapse_dynamic_segments(path) == path


@pytest.mark.parametrize(("sampled", "has_exemplar"), [(True, True), (False, False)])
def test_exemplar_only_for_sampled_traces(sampled: bool, has_exemplar: bool) -> None:
    trace_api = pytest.importorskip("opentelemetry.trace")
    from fastapiobserver.metrics.prometheus import _get_trace_exemplar

    context = trace_api.SpanContext(
        trace_id=0x1234,
        span_id=0x5678,
        is_remote=False,
        trace_flags=trace_api.TraceFlags(trace_api.TraceFlags.SAMPLED if sampled else 0),
    )
    with trace_api.use_span(trace_api.NonRecordingSpan(context)):
        assert (_get_trace_exemplar() is not None) is has_exemplar


def test_workers_can_start_and_be_scraped_while_another_creates_its_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("prometheus_client")
    from prometheus_client.mmap_dict import MmapedDict, mmap_key

    from fastapiobserver.metrics import mount_metrics_endpoint, prometheus

    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))
    values = MmapedDict(str(tmp_path / "counter_1234.db"))
    values.write_value(mmap_key("jobs", "jobs_total", (), (), "Jobs"), 7, 0)
    values.close()
    # What prometheus_client has made of a file until it sets its size. Reading it raises.
    (tmp_path / "counter_4321.db").touch()

    app = FastAPI()
    mount_metrics_endpoint(app)
    client = TestClient(app)
    assert "\njobs_total 7.0\n" in client.get("/metrics").text
    assert "\njobs_total 7.0\n" in client.get("/metrics", params={"name[]": "jobs_total"}).text

    assert not prometheus._has_content(str(tmp_path / "deleted.db"))


def test_prometheus_multiprocess_validation_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapiobserver.metrics.prometheus import _validate_multiprocess_dir

    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))
    _validate_multiprocess_dir()

    (tmp_path / "file.txt").write_text("")
    for bad_dir in (tmp_path / "missing", tmp_path / "file.txt"):
        monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(bad_dir))
        with pytest.raises(RuntimeError, match="existing, writable directory"):
            _validate_multiprocess_dir()

    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))
    monkeypatch.setattr(os, "access", lambda *_args: False)
    with pytest.raises(RuntimeError, match="existing, writable directory"):
        _validate_multiprocess_dir()


def test_mark_prometheus_process_dead_removes_live_gauge_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The client selects its value implementation at first import. This test
    # changes only the cleanup directory, not the process's metrics mode.
    pytest.importorskip("prometheus_client")
    from fastapiobserver import mark_prometheus_process_dead

    dead_gauge = tmp_path / "gauge_liveall_4321.db"
    dead_gauge.write_bytes(b"")
    other_worker = tmp_path / "gauge_liveall_9999.db"
    other_worker.write_bytes(b"")
    monkeypatch.delenv("PROMETHEUS_MULTIPROC_DIR", raising=False)
    mark_prometheus_process_dead(4321)
    assert dead_gauge.exists()

    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))

    mark_prometheus_process_dead(4321)

    assert not dead_gauge.exists()
    assert other_worker.exists()

    # A scrape can delete the file first. Gunicorn stops if its child_exit hook raises.
    monkeypatch.setattr("prometheus_client.multiprocess.os.remove", _raise(FileNotFoundError))
    mark_prometheus_process_dead(9999)


def _raise(error: type[Exception]) -> Callable[..., None]:
    def fail(*_args: object) -> None:
        raise error

    return fail


@pytest.mark.skipif(sys.platform == "win32", reason="can't tell there if a worker still runs")
def test_a_scrape_forgets_dead_workers_only_if_files_are_named_after_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapiobserver.metrics.prometheus import _forget_dead_workers

    def files() -> set[str]:
        return {path.name for path in tmp_path.iterdir()}

    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))
    dead = "gauge_livesum_999999999.db"  # higher than any process ID
    kept = {"counter_999999999.db", "gauge_livesum_1.db"}  # process 1 runs, as root
    for name in {dead} | kept:
        (tmp_path / name).touch()

    _forget_dead_workers()  # it could be the number of a worker that runs
    assert files() == {dead} | kept

    kept.add(own_file := f"gauge_livesum_{os.getpid()}.db")
    (tmp_path / own_file).touch()
    with monkeypatch.context() as patched:
        patched.setattr("prometheus_client.multiprocess.os.remove", _raise(PermissionError))
        _forget_dead_workers()  # a scrape works even so
    assert files() == {dead} | kept

    _forget_dead_workers()
    assert files() == kept
