"""GcpBackend against in-memory fakes (no Google libraries needed)."""

import json
import sys
import types
from datetime import UTC, datetime

import pytest

from openvas_mcp.config import Settings
from openvas_mcp.policy import PolicyError


class NotFound(Exception):
    pass


@pytest.fixture(autouse=True)
def fake_google(monkeypatch):
    google = types.ModuleType("google")
    cloud = types.ModuleType("google.cloud")
    compute_v1 = types.ModuleType("google.cloud.compute_v1")
    compute_v1.Instance = lambda **kw: types.SimpleNamespace(**kw)
    api_core = types.ModuleType("google.api_core")
    exceptions = types.ModuleType("google.api_core.exceptions")
    exceptions.NotFound = NotFound
    cloud.compute_v1 = compute_v1
    for name, mod in {
        "google": google,
        "google.cloud": cloud,
        "google.cloud.compute_v1": compute_v1,
        "google.api_core": api_core,
        "google.api_core.exceptions": exceptions,
    }.items():
        monkeypatch.setitem(sys.modules, name, mod)


class Blob:
    def __init__(self, store, name):
        self.store, self.name = store, name

    def upload_from_string(self, data, content_type=None):
        self.store[self.name] = data.encode() if isinstance(data, str) else data

    def download_as_bytes(self):
        if self.name not in self.store:
            raise NotFound(self.name)
        return self.store[self.name]

    def delete(self):
        self.store.pop(self.name, None)

    @property
    def updated(self):
        return datetime(2026, 12, 1, tzinfo=UTC)


class Bucket:
    def __init__(self, store):
        self.store = store

    def blob(self, name):
        return Blob(self.store, name)


class Storage:
    def __init__(self):
        self.objects = {}

    def bucket(self, _):
        return Bucket(self.objects)

    def list_blobs(self, _, prefix=""):
        return [Blob(self.objects, k) for k in sorted(self.objects) if k.startswith(prefix)]


class Op:
    def result(self, timeout=None):
        return None


class Compute:
    def __init__(self):
        self.instances = {}
        self.deleted = []

    def insert(self, project, zone, source_instance_template, instance_resource):
        self.instances[instance_resource.name] = types.SimpleNamespace(
            name=instance_resource.name,
            status="PROVISIONING",
            creation_timestamp="2026-12-17T10:00:00Z",
            labels=instance_resource.labels,
            template=source_instance_template,
        )
        return Op()

    def get(self, project, zone, instance):
        if instance not in self.instances:
            raise NotFound(instance)
        return self.instances[instance]

    def list(self, project, zone, filter):
        assert "openvas-scan" in filter
        return list(self.instances.values())

    def delete(self, project, zone, instance):
        self.deleted.append(instance)


@pytest.fixture
def backend():
    from openvas_mcp.backends.gcp import GcpBackend

    s = Settings(
        cloud="gcp",
        gcp_project="p",
        gcp_zone="us-central1-a",
        instance_template="projects/p/global/instanceTemplates/openvas-scan-1",
        instance_prefix="openvas-scan",
        bucket="b",
    )
    return GcpBackend(s, compute=Compute(), storage_client=Storage())


def test_render_env_and_labels():
    from openvas_mcp.backends.gcp import label_value, new_scan_id, render_env

    assert render_env({"TARGETS": "10.0.0.0/24", "ALIVE_TEST": "ICMP & TCP-ACK Service Ping"}).splitlines() == [
        "TARGETS=10.0.0.0/24",
        "ALIVE_TEST=ICMP & TCP-ACK Service Ping",
    ]
    for bad in ({"TARGETS": "x\nEVIL=1"}, {"lower": "x"}, {"A": "x # y"}):
        with pytest.raises(PolicyError):
            render_env(bad)
    assert label_value("Alice.Smith@Corp") == "alice-smith-corp"
    assert new_scan_id("openvas-scan", datetime(2026, 12, 1, 8, 0, tzinfo=UTC)) == "openvas-scan-20261201-080000"


def test_start_status_stop(backend):
    res = backend.start_scan("Alice", ["10.10.4.0/24"], {"PORT_LIST_ID": "x", "EXCLUDE_HOSTS": ""})
    sid = res["scan_id"]
    assert backend.validate_scan_id(sid) == sid
    req = backend.bucket.store[f"requests/{sid}.env"].decode()
    assert "TARGETS=10.10.4.0/24" in req and "REQUESTED_BY=Alice" in req and "EXCLUDE_HOSTS" not in req
    inst = backend.compute.instances[sid]
    assert inst.labels == {"openvas-scan": "true", "requested-by": "alice"}
    assert inst.template.endswith("openvas-scan-1")

    assert backend.active_scans()[0]["phase"] == "booting"
    assert "booting" in backend.recent_log(sid, 5)[0]

    backend.bucket.store[f"status/{sid}.json"] = json.dumps(
        {"phase": "scanning", "progress": "42", "recent_log": ["a", "b", "c"]}
    ).encode()
    assert backend.get_scan(sid)["progress_percent"] == "42"
    assert backend.recent_log(sid, 2) == ["b", "c"]

    assert "STOP_REQUESTED" in backend.stop_scan(sid, "alice", force=False)
    assert f"requests/{sid}.stop" in backend.bucket.store
    backend.stop_scan(sid, "alice", force=True)
    assert backend.compute.deleted == [sid]


def test_ids_and_missing(backend):
    for bad in ["other-vm", "openvas-scan-", "openvas-scan-../x", "OPENVAS-SCAN-1"]:
        with pytest.raises(PolicyError):
            backend.validate_scan_id(bad)
    assert backend.get_scan("openvas-scan-nope") is None
    with pytest.raises(PolicyError):
        backend.stop_scan("openvas-scan-nope", "alice", False)


def test_reports_listing_shared(backend):
    store = backend.bucket.store
    store["reports/2026/11/20261101T020000Z/summary.json"] = b'{"status": "Done"}'
    store["reports/2026/12/20261201T020000Z/summary.json"] = b'{"status": "Done"}'
    store["reports/2026/12/20261201T020000Z/report.csv"] = b"x"
    runs = backend.list_runs(None, 10)
    assert [r["run_id"] for r in runs] == ["20261201T020000Z", "20261101T020000Z"]
    assert backend.list_runs("2026/11", 10)[0]["run_id"] == "20261101T020000Z"
    assert backend.get_summary("20261201T020000Z")["status"] == "Done"
