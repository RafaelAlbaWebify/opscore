"""Synthetic, offline regression tests for SF-CR-02."""

import asyncio
import socket
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier

import httpx
import pytest
from fastapi.testclient import TestClient

from opscore.analysis import analyze
from opscore.api import create_app
from opscore.collectors import CollectorRequest, collect_target
from opscore.demo import load_bundle
from opscore.models import EvidenceItem
from opscore.operational_import import OperationalImport, normalize_import
from opscore.storage import IncidentStore

SAMPLE = Path("samples/incidents/orders-service-unavailable.json")
INC = "inc-orders-001"
NOW = datetime(2026, 7, 14, 8, 10, tzinfo=UTC)


def item(name, kind="operator-observation", data=None):
    return EvidenceItem(
        evidence_id=f"ev-sf-{name}",
        evidence_type=kind,
        source_system="synthetic",
        target_reference="orders-web",
        collected_at=NOW,
        normalized_data=data or {},
    )


def test_concurrent_append(tmp_path):
    store = IncidentStore(tmp_path)
    store.save_bundle(load_bundle(SAMPLE))
    writers = [IncidentStore(tmp_path), IncidentStore(tmp_path)]
    barrier = Barrier(2)

    def write(index):
        barrier.wait(timeout=5)
        writers[index].append_evidence(INC, [item(str(index))])

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(write, range(2)))
    assert {"ev-sf-0", "ev-sf-1"} <= {x.evidence_id for x in store.load_bundle(INC).evidence}
    revisions = store.list_revisions(INC)
    assert len(revisions) == 3
    assert store.get_revision(INC, 1).payload == load_bundle(SAMPLE).model_dump(mode="json")
    assert store.get_revision(INC, 3).payload == store.load_bundle(INC).model_dump(mode="json")


def test_concurrent_api_duplicate(tmp_path):
    app = create_app(tmp_path)
    with TestClient(app) as client:
        payload = load_bundle(SAMPLE).model_dump(mode="json")
        assert client.post("/api/incidents", json=payload).status_code == 201
        barrier = Barrier(2)

        def write(_):
            barrier.wait(timeout=5)
            with TestClient(app) as other:
                return other.post(
                    f"/api/incidents/{INC}/evidence",
                    json=item("duplicate").model_dump(mode="json"),
                ).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(write, range(2))) == [201, 409]
    assert len(IncidentStore(tmp_path).list_revisions(INC)) == 2


def test_concurrent_create(tmp_path):
    app = create_app(tmp_path)
    payload = load_bundle(SAMPLE).model_dump(mode="json")
    barrier = Barrier(2)

    def create(_):
        barrier.wait(timeout=5)
        with TestClient(app) as client:
            return client.post("/api/incidents", json=payload).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(create, range(2))) == [201, 409]
    assert len(IncidentStore(tmp_path).list_revisions(INC)) == 1


def test_commit_failure_restores_json(tmp_path, monkeypatch):
    store = IncidentStore(tmp_path)
    store.save_bundle(load_bundle(SAMPLE))
    original = store.load_bundle(INC)
    path = store._bundle_path(INC)
    original_bytes = path.read_bytes().replace(b"\n", b"\r\n")
    path.write_bytes(original_bytes)

    class FailingConnection(sqlite3.Connection):
        def commit(self):
            raise sqlite3.OperationalError("synthetic commit failure")

    def connect():
        connection = sqlite3.connect(store.history.database_path, factory=FailingConnection)
        connection.row_factory = sqlite3.Row
        return connection

    monkeypatch.setattr(store.history, "_connect", connect)
    with pytest.raises(sqlite3.OperationalError, match="synthetic commit failure"):
        store.append_evidence(INC, [item("rollback")])
    assert store.load_bundle(INC) == original
    assert path.read_bytes() == original_bytes
    assert len(store.list_revisions(INC)) == 1


def test_divergence_refuses_new_write(tmp_path):
    store = IncidentStore(tmp_path)
    store.save_bundle(load_bundle(SAMPLE))
    current = store.load_bundle(INC)
    current.evidence.append(item("external"))
    store._bundle_path(INC).write_text(current.model_dump_json(), encoding="utf-8")
    with pytest.raises(RuntimeError, match="differs"):
        store.append_evidence(INC, [item("new")])
    assert store.load_bundle(INC) == current
    assert len(store.list_revisions(INC)) == 1


def test_json_only_workspace(tmp_path):
    store = IncidentStore(tmp_path)
    store._bundle_path(INC).write_text(load_bundle(SAMPLE).model_dump_json(), encoding="utf-8")
    updated = store.append_evidence(INC, [item("legacy")])
    assert updated.evidence[-1].evidence_id == "ev-sf-legacy"
    assert len(store.list_revisions(INC)) == 1


def test_contradictions_have_distinct_stable_ids():
    bundle = load_bundle(SAMPLE)
    bundle.evidence = [
        item("ok", "http-response", {"status": 200}),
        item("bad1", "http-response", {"status": 503}),
        item("bad2", "http-response", {"status": 502}),
    ]

    def ids():
        return [
            f.finding_id
            for f in analyze(bundle).findings
            if f.code == "CONTRADICTORY_AVAILABILITY_EVIDENCE"
        ]

    before = ids()
    assert len(before) == len(set(before)) == 2, "SF02 duplicate finding IDs"
    bundle.evidence.reverse()
    assert set(ids()) == set(before)


@pytest.mark.parametrize(
    "addresses,reason",
    [
        pytest.param(["10.0.0.1"], "public_only_policy", id="private"),
        pytest.param(["8.8.8.8", "10.0.0.1"], "public_only_policy", id="mixed"),
        pytest.param([], "no_resolved_address", id="dns-empty"),
    ],
)
def test_skip_is_not_transport_failure(monkeypatch, addresses, reason):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **k: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0)) for address in addresses
        ],
    )

    def forbidden(*args, **kwargs):
        pytest.fail("Connection must not be attempted")

    monkeypatch.setattr(httpx.Client, "stream", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    evidence = collect_target(
        CollectorRequest(
            url="https://example.test",
            target_reference="orders-web",
            source_location="test",
            public_only=True,
        )
    )
    bundle = load_bundle(SAMPLE)
    bundle.evidence = [
        *evidence,
        item("success", "http-response", {"status": 200}).model_copy(
            update={"collected_at": evidence[0].collected_at},
        ),
    ]
    codes = {f.code for f in analyze(bundle).findings}
    assert "DNS_OK_HTTP_UNAVAILABLE" not in codes, "SF02 skipped connection false alert"
    assert "CONTRADICTORY_AVAILABILITY_EVIDENCE" not in codes
    for observation in evidence[1:]:
        assert observation.normalized_data["connection_attempted"] is False
        assert observation.normalized_data["skip_reason"] == reason
        assert observation.collection_status == "partial"


@pytest.mark.parametrize(
    "url,host,sni",
    [
        pytest.param(
            "http://münich.example:8443/path",
            "xn--mnich-kva.example:8443",
            "xn--mnich-kva.example",
            id="idna",
        ),
        pytest.param("http://[2001:db8::1]:8080", "[2001:db8::1]:8080", "2001:db8::1", id="ipv6"),
        pytest.param("http://example.test", "example.test", "example.test", id="ascii"),
    ],
)
def test_idna_proxy_and_no_redirect(monkeypatch, url, host, sni):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 0))],
    )
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:8080")
    original = httpx.Client
    seen = []

    class ForbiddenBody(httpx.SyncByteStream):
        def __iter__(self):
            pytest.fail("Response body must not be downloaded")

        def close(self):
            pass

    def handler(request):
        seen.append(request)
        assert request.url.host == "192.0.2.1"
        assert request.headers["host"] == host
        assert request.extensions["sni_hostname"] == sni
        return httpx.Response(
            302,
            headers={"Location": "http://other.invalid"},
            stream=ForbiddenBody(),
        )

    def factory(**kwargs):
        assert kwargs["trust_env"] is False
        assert kwargs["follow_redirects"] is False
        return original(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "Client", factory)
    evidence = collect_target(
        CollectorRequest(
            url=url,
            target_reference="orders-web",
            source_location="test",
        )
    )
    assert evidence[1].normalized_data["status"] == 302, "SF02 invalid Host/SNI"
    assert len(seen) == 1


def import_payload(format="json"):
    return dict(
        kind="application-log",
        target_reference="orders-web",
        collected_at=NOW.isoformat(),
        content='[{"status_code": 503}]',
        input_format=format,
    )


def test_import_identity_includes_format():
    first = normalize_import(OperationalImport(**import_payload()))
    second = normalize_import(OperationalImport(**import_payload("text")))
    assert first.evidence_id != second.evidence_id, "SF02 import format collision"
    assert first.normalized_data["source_sha256"] == second.normalized_data["source_sha256"]
    assert first.normalized_data["signal_counts"]["APP_HTTP_5XX"] == 1
    default = import_payload()
    del default["input_format"]
    assert normalize_import(OperationalImport(**default)).evidence_id == first.evidence_id
    default["collected_at"] = "2026-07-14T08:20:00Z"
    assert normalize_import(OperationalImport(**default)).evidence_id == first.evidence_id


def test_legacy_import_ambiguous(tmp_path):
    store = IncidentStore(tmp_path)
    bundle = load_bundle(SAMPLE)
    imported = normalize_import(OperationalImport(**import_payload()))
    old = imported.model_copy(
        update={
            "evidence_id": "ev-operational-legacy",
            "normalized_data": {
                k: v for k, v in imported.normalized_data.items() if k != "input_format"
            },
        }
    )
    bundle.evidence.append(old)
    store.save_bundle(bundle)
    with TestClient(create_app(tmp_path)) as client:
        response = client.post(f"/api/incidents/{INC}/operational-import", json=import_payload())
    assert response.status_code == 409
    assert len(store.list_revisions(INC)) == 1


def test_transport_limit_before_decode(tmp_path, monkeypatch):
    from opscore import import_limit

    monkeypatch.setattr(import_limit, "MAX_TRANSPORT_BYTES", 128)
    store = IncidentStore(tmp_path)
    store.save_bundle(load_bundle(SAMPLE))
    with TestClient(create_app(tmp_path)) as client:
        response = client.post(f"/api/incidents/{INC}/operational-import", content=b"x" * 129)
    assert response.status_code == 413, "SF02 missing transport cap"
    assert response.json() == {"detail": "Operational import too large"}
    assert len(store.list_revisions(INC)) == 1


def test_chunked_limit_and_route_isolation(monkeypatch):
    from opscore import import_limit

    monkeypatch.setattr(import_limit, "MAX_TRANSPORT_BYTES", 8)

    async def exercise(path):
        events = iter(
            [
                {"type": "http.request", "body": b"12345", "more_body": True},
                {"type": "http.request", "body": b"6789", "more_body": False},
            ]
        )
        sent = []

        async def receive():
            return next(events)

        async def send(message):
            sent.append(message)

        async def downstream(scope, receive, send):
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        await import_limit.OperationalImportLimit(downstream)(
            {"type": "http", "method": "POST", "path": path, "headers": []}, receive, send
        )
        return sent[0]["status"]

    assert asyncio.run(exercise(f"/api/incidents/{INC}/operational-import")) == 413
    assert asyncio.run(exercise(f"/api/incidents/{INC}/evidence")) == 204


def test_concurrent_bootstrap(tmp_path):
    barrier = Barrier(2)

    def initialize(_):
        barrier.wait(timeout=5)
        return IncidentStore(tmp_path).list_revisions(INC)

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(initialize, range(2))) == [[], []]


def test_concurrent_distinct_api_routes(tmp_path, monkeypatch):
    app = create_app(tmp_path)
    with TestClient(app) as client:
        payload = load_bundle(SAMPLE).model_dump(mode="json")
        assert client.post("/api/incidents", json=payload).status_code == 201
    barrier = Barrier(2)
    original = IncidentStore.save_bundle

    def synchronized_old_write(self, bundle, **kwargs):
        # On the original API, both callers reach save_bundle with stale snapshots.
        # The corrected append operation does not use this old read/write path.
        barrier.wait(timeout=5)
        return original(self, bundle, **kwargs)

    monkeypatch.setattr(IncidentStore, "save_bundle", synchronized_old_write)

    def write(index):
        with TestClient(app) as client:
            if index == 0:
                return client.post(
                    f"/api/incidents/{INC}/evidence",
                    json=item("race").model_dump(mode="json"),
                ).status_code
            return client.post(
                f"/api/incidents/{INC}/operational-import",
                json=import_payload(),
            ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(write, range(2))) == [201, 201]
    current = IncidentStore(tmp_path).load_bundle(INC)
    assert "ev-sf-race" in {x.evidence_id for x in current.evidence}, "SF02 concurrent loss"
    assert any(x.source_system == "opscore-operational-import" for x in current.evidence), (
        "SF02 concurrent loss"
    )


def test_real_transport_failure_and_legacy_evidence(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 0))],
    )

    def fail(*args, **kwargs):
        raise httpx.ConnectError("synthetic failure")

    monkeypatch.setattr(httpx.Client, "stream", fail)
    evidence = collect_target(
        CollectorRequest(
            url="http://example.test",
            target_reference="orders-web",
            source_location="test",
        )
    )
    assert evidence[1].normalized_data["connection_attempted"] is True
    bundle = load_bundle(SAMPLE)
    bundle.evidence = evidence
    assert "DNS_OK_HTTP_UNAVAILABLE" in {f.code for f in analyze(bundle).findings}
    del evidence[1].normalized_data["connection_attempted"]
    assert "DNS_OK_HTTP_UNAVAILABLE" in {f.code for f in analyze(bundle).findings}


def test_decoded_import_limit_and_privacy(tmp_path, monkeypatch):
    from opscore import operational_import

    monkeypatch.setattr(operational_import, "MAX_IMPORT_BYTES", 32)
    secret = "SYNTHETIC_PRIVATE_MARKER"
    payload = import_payload("text")
    payload["content"] = secret.ljust(32, " ")
    store = IncidentStore(tmp_path)
    store.save_bundle(load_bundle(SAMPLE))
    with TestClient(create_app(tmp_path)) as client:
        response = client.post(f"/api/incidents/{INC}/operational-import", json=payload)
        assert response.status_code == 201
        assert secret not in response.text
        payload["content"] += "x"
        response = client.post(f"/api/incidents/{INC}/operational-import", json=payload)
        assert response.status_code == 422
        assert secret not in response.text
    assert len(store.list_revisions(INC)) == 2
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert secret.encode() not in path.read_bytes()


def _process_append(workspace, barrier, name):
    store = IncidentStore(workspace)
    barrier.wait(timeout=15)
    store.append_evidence(INC, [item(name)])


def test_append_across_processes(tmp_path):
    import multiprocessing

    store = IncidentStore(tmp_path)
    store.save_bundle(load_bundle(SAMPLE))
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(2)
    processes = [
        context.Process(target=_process_append, args=(tmp_path, barrier, name))
        for name in ("process1", "process2")
    ]
    try:
        for process in processes:
            process.start()
        for process in processes:
            process.join(timeout=20)
        assert [process.exitcode for process in processes] == [0, 0]
    finally:
        for process in processes:
            if process.pid is not None and process.is_alive():
                process.terminate()
                process.join(timeout=5)
    assert {"ev-sf-process1", "ev-sf-process2"} <= {
        x.evidence_id for x in store.load_bundle(INC).evidence
    }
    assert len(store.list_revisions(INC)) == 3


def test_file_publish_failure_rolls_back_history(tmp_path, monkeypatch):
    store = IncidentStore(tmp_path)
    store.save_bundle(load_bundle(SAMPLE))
    path = store._bundle_path(INC)
    previous = path.read_bytes()

    def fail(*args, **kwargs):
        raise OSError("synthetic publication failure")

    monkeypatch.setattr(store, "_write_text_atomic", fail)
    with pytest.raises(OSError, match="publication failure"):
        store.append_evidence(INC, [item("not-saved")])
    assert path.read_bytes() == previous
    assert len(store.list_revisions(INC)) == 1


def test_transport_exact_limit_replays_body(monkeypatch):
    from opscore import import_limit

    monkeypatch.setattr(import_limit, "MAX_TRANSPORT_BYTES", 8)

    async def exercise():
        events = iter(
            [
                {"type": "http.request", "body": b"12345", "more_body": True},
                {"type": "http.request", "body": b"678", "more_body": False},
            ]
        )
        received = []

        async def receive():
            return next(events)

        async def send(message):
            raise AssertionError(f"Unexpected rejection: {message}")

        async def downstream(scope, receive, send):
            received.append(await receive())

        await import_limit.OperationalImportLimit(downstream)(
            {
                "type": "http",
                "method": "POST",
                "path": f"/api/incidents/{INC}/operational-import",
                "headers": [(b"content-length", b"2")],
            },
            receive,
            send,
        )
        return received

    assert asyncio.run(exercise()) == [
        {"type": "http.request", "body": b"12345678", "more_body": False},
    ]


def test_api_distinguishes_formats_and_duplicates(tmp_path):
    store = IncidentStore(tmp_path)
    store.save_bundle(load_bundle(SAMPLE))
    with TestClient(create_app(tmp_path)) as client:
        endpoint = f"/api/incidents/{INC}/operational-import"
        assert client.post(endpoint, json=import_payload()).status_code == 201
        assert client.post(endpoint, json=import_payload("text")).status_code == 201
        assert client.post(endpoint, json=import_payload()).status_code == 409
        assert client.post(endpoint, json=import_payload("text")).status_code == 409
    assert len(store.list_revisions(INC)) == 3
