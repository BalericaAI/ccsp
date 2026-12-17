"""End-to-end: real MCP server over HTTP with a fake AWS backend."""

import json
import socket
import threading
import time
import urllib.error
import urllib.request

import pytest
import uvicorn

from openvas_mcp.auth import TokenStore, hash_token, new_token
from openvas_mcp.config import Settings
from openvas_mcp.server import build_server

OP, VIEW = new_token(), new_token()


class FakeBackend:
    def __init__(self):
        self.started = []
        self.stopped = []

    def validate_scan_id(self, scan_id):
        from openvas_mcp.policy import PolicyError

        if not scan_id.startswith("scan-"):
            raise PolicyError("bad scan id")
        return scan_id

    def active_scans(self):
        return [{"scan_id": "scan-1", "requested_by": "alice"}] if self.started else []

    def recent_finished(self):
        return []

    def get_scan(self, scan_id):
        return {"scan_id": scan_id}

    def recent_log(self, scan_id, lines):
        return ["feeds still loading"]

    def start_scan(self, user, targets, env):
        self.started.append((user, targets, env))
        return {"scan_id": "scan-1", "status": "PROVISIONING"}

    def stop_scan(self, scan_id, user, force):
        self.stopped.append((scan_id, user, force))
        return "STOP_REQUESTED"

    def presign(self, run_id, formats):
        return {f"report.{f}": f"https://example.invalid/{run_id}/{f}?sig=1&x=2" for f in formats}


@pytest.fixture(scope="module")
def server_url():
    settings = Settings(
        public_url="https://openvas-mcp.example.com",
        allowed_cidrs=["10.10.0.0/16"],
        default_targets=["10.10.0.0/24"],
    )
    users = {
        "alice": {"sha256": hash_token(OP), "role": "operator"},
        "bob": {"sha256": hash_token(VIEW), "role": "viewer"},
    }
    store = TokenStore(lambda: json.dumps({"users": users}))
    backend = FakeBackend()
    app = build_server(settings, backend, store).streamable_http_app(
        stateless_http=True, json_response=True, host="0.0.0.0"
    )
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}", backend
    srv.should_exit = True
    t.join(5)


def rpc(base, method, params=None, token=None, host="openvas-mcp.example.com"):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}).encode()
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-06-18",
        "Host": host,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(f"{base}/mcp", data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def call(base, tool, args, token):
    status, body = rpc(base, "tools/call", {"name": tool, "arguments": args}, token)
    assert status == 200, body
    res = body["result"]
    text = res["content"][0]["text"] if res.get("content") else ""
    return res.get("isError", False), res.get("structuredContent") or text


def test_healthz_is_open(server_url):
    base, _ = server_url
    with urllib.request.urlopen(f"{base}/healthz", timeout=5) as r:
        assert r.status == 200


def test_missing_or_bad_token_is_401(server_url):
    base, _ = server_url
    assert rpc(base, "tools/list")[0] == 401
    assert rpc(base, "tools/list", token=new_token())[0] == 401


def test_viewer_can_read_but_not_scan(server_url):
    base, backend = server_url
    err, who = call(base, "whoami", {}, VIEW)
    assert not err and "bob" in json.dumps(who)
    err, msg = call(base, "start_scan", {}, VIEW)
    assert err and "not allowed" in json.dumps(msg)
    assert backend.started == []


def test_operator_scan_respects_allowlist_and_concurrency(server_url):
    base, backend = server_url
    err, msg = call(base, "start_scan", {"targets": ["8.8.8.8"]}, OP)
    assert err and "outside" in json.dumps(msg)
    err, res = call(base, "start_scan", {"targets": ["10.10.4.0/24"]}, OP)
    assert not err, res
    assert backend.started[0][0] == "alice" and backend.started[0][1] == ["10.10.4.0/24"]
    err, msg = call(base, "start_scan", {}, OP)
    assert err and "already running" in json.dumps(msg)


def test_download_report_commands(server_url):
    base, _ = server_url
    err, res = call(base, "download_report", {"run_id": "20261201T080000Z", "formats": ["csv"]}, VIEW)
    assert not err, res
    text = json.dumps(res)
    assert "Desktop/OpenVAS-Reports/20261201T080000Z" in text and "curl -fsSL" in text
    err, msg = call(base, "download_report", {"run_id": "../../x"}, VIEW)
    assert err


def test_status_and_stop(server_url):
    base, backend = server_url
    err, res = call(base, "scan_status", {}, VIEW)
    assert not err and "feeds still loading" in json.dumps(res)
    err, msg = call(base, "stop_scan", {"scan_id": "scan-1"}, VIEW)
    assert err and "not allowed" in json.dumps(msg)
    err, msg = call(base, "stop_scan", {"scan_id": "../../etc"}, OP)
    assert err
    err, res = call(base, "stop_scan", {"scan_id": "scan-1", "force": True}, OP)
    assert not err and backend.stopped[-1] == ("scan-1", "alice", True)
