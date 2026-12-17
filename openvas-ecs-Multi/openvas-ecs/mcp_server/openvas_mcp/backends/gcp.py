"""GCP backend: a Compute Engine VM per scan, GCS for requests/status/reports.

Bucket layout (one bucket):
    config/compose.yaml, config/defaults.env   written by Terraform
    requests/<scan_id>.env                     per-scan overrides (this server writes it)
    requests/<scan_id>.stop                    graceful stop flag (this server writes it)
    status/<scan_id>.json                      heartbeat the runner rewrites every minute
    reports/YYYY/MM/<run_id>/...               results

The VM (created from the instance template) reads its request on boot, runs
the Greenbone stack + runner with Docker Compose, then deletes itself.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from ..config import Settings
from ..policy import PolicyError
from .base import ScanBackend

_ENV_KEY = re.compile(r"^[A-Z][A-Z0-9_]*$")
_ACTIVE = {"PROVISIONING", "STAGING", "RUNNING", "STOPPING", "SUSPENDING", "REPAIRING"}


def label_value(value: str) -> str:
    """GCE label values: lowercase letters, digits, - and _, max 63."""
    return re.sub(r"[^a-z0-9_-]", "-", value.lower())[:63]


def render_env(env: dict[str, str]) -> str:
    """KEY=VALUE lines for a Compose env_file. Refuses anything that could inject lines."""
    lines = []
    for k, v in env.items():
        if not _ENV_KEY.match(k):
            raise PolicyError(f"bad env key {k!r}")
        v = str(v)
        if any(c in v for c in "\r\n\0#"):
            raise PolicyError(f"bad character in value for {k}")
        lines.append(f"{k}={v}")
    return "\n".join(lines) + "\n"


def new_scan_id(prefix: str, now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    return f"{prefix}-{now:%Y%m%d-%H%M%S}"


class GcpBackend(ScanBackend):
    def __init__(self, settings: Settings, compute=None, storage_client=None):
        super().__init__()
        self.s = settings
        self.report_prefix = settings.report_prefix
        self.scan_id_hint = f"VM name like {settings.instance_prefix}-20261201-080000"
        self._id_re = re.compile(rf"^{re.escape(settings.instance_prefix)}-[a-z0-9-]{{1,40}}$")
        if compute is None:
            from google.cloud import compute_v1

            compute = compute_v1.InstancesClient()
        if storage_client is None:
            from google.cloud import storage

            storage_client = storage.Client(project=settings.gcp_project)
        self.compute = compute
        self.bucket = storage_client.bucket(settings.bucket)
        self._storage = storage_client

    # ------------------------------------------------------------------ helpers

    def _status_doc(self, scan_id: str) -> dict[str, Any] | None:
        blob = self.bucket.blob(f"status/{scan_id}.json")
        try:
            return json.loads(blob.download_as_bytes())
        except Exception:
            return None

    def _instance(self, scan_id: str):
        from google.api_core.exceptions import NotFound

        try:
            return self.compute.get(project=self.s.gcp_project, zone=self.s.gcp_zone, instance=scan_id)
        except NotFound:
            return None

    def _view(self, inst, doc: dict[str, Any] | None, name: str | None = None) -> dict[str, Any]:
        doc = doc or {}
        labels = dict(getattr(inst, "labels", {}) or {}) if inst is not None else {}
        return {
            "scan_id": inst.name if inst is not None else name,
            "vm_status": inst.status if inst is not None else "DELETED",
            "created_at": inst.creation_timestamp if inst is not None else None,
            "requested_by": doc.get("requested_by") or labels.get("requested-by"),
            "phase": doc.get("phase", "booting" if inst is not None else "unknown"),
            "scan_status": doc.get("scan_status"),
            "progress_percent": doc.get("progress"),
            "run_id": doc.get("run_id"),
            "exit_code": doc.get("exit_code"),
            "status_updated": doc.get("updated_utc"),
        }

    # ------------------------------------------------------------------ scans

    def validate_scan_id(self, scan_id: str) -> str:
        sid = (scan_id or "").strip()
        if not self._id_re.match(sid):
            raise PolicyError(f"scan_id must be a {self.scan_id_hint} (see scan_status)")
        return sid

    def active_scans(self) -> list[dict[str, Any]]:
        out = []
        for inst in self.compute.list(
            project=self.s.gcp_project, zone=self.s.gcp_zone, filter='labels.openvas-scan = "true"'
        ):
            if inst.status in _ACTIVE:
                out.append(self._view(inst, self._status_doc(inst.name)))
        return sorted(out, key=lambda x: x["created_at"] or "", reverse=True)

    def recent_finished(self) -> list[dict[str, Any]]:
        active = {s["scan_id"] for s in self.active_scans()}
        blobs = [
            b
            for b in self._storage.list_blobs(self.s.bucket, prefix="status/")
            if b.name.endswith(".json") and b.name[len("status/") : -5] not in active
        ]
        blobs.sort(key=lambda b: b.updated, reverse=True)
        out = []
        for b in blobs[:10]:
            name = b.name[len("status/") : -5]
            out.append(self._view(None, self._status_doc(name), name))
        return out

    def get_scan(self, scan_id: str) -> dict[str, Any] | None:
        inst = self._instance(scan_id)
        doc = self._status_doc(scan_id)
        if inst is None and doc is None:
            return None
        return self._view(inst, doc, scan_id)

    def recent_log(self, scan_id: str, lines: int = 20) -> list[str]:
        doc = self._status_doc(scan_id)
        if not doc:
            return ["(runner hasn't reported yet: the VM is booting, installing Docker or pulling images)"]
        return list(doc.get("recent_log", []))[-lines:]

    def start_scan(self, user: str, targets: list[str], env: dict[str, str]) -> dict[str, Any]:
        from google.cloud import compute_v1

        scan_id = new_scan_id(self.s.instance_prefix)
        request = {
            "TARGETS": ",".join(targets),
            "REQUESTED_BY": user,
            "SCAN_NAME": f"mcp-{user}",
            **{k: v for k, v in env.items() if v != ""},
        }
        req_blob = self.bucket.blob(f"requests/{scan_id}.env")
        req_blob.upload_from_string(render_env(request), content_type="text/plain")
        try:
            op = self.compute.insert(
                project=self.s.gcp_project,
                zone=self.s.gcp_zone,
                source_instance_template=self.s.instance_template,
                instance_resource=compute_v1.Instance(
                    name=scan_id,
                    labels={"openvas-scan": "true", "requested-by": label_value(user)},
                ),
            )
            op.result(timeout=180)
        except Exception:
            req_blob.delete()
            raise
        return {"scan_id": scan_id, "status": "PROVISIONING"}

    def stop_scan(self, scan_id: str, user: str, force: bool = False) -> str:
        if self._instance(scan_id) is None:
            raise PolicyError(f"{scan_id} is not running")
        if force:
            self.compute.delete(project=self.s.gcp_project, zone=self.s.gcp_zone, instance=scan_id)
            return "DELETING (no report)"
        self.bucket.blob(f"requests/{scan_id}.stop").upload_from_string(f"stopped by {user}\n")
        return "STOP_REQUESTED (runner checks every minute, then uploads a partial report)"

    # ------------------------------------------------------------------ storage primitives

    def _list_keys(self, prefix: str) -> list[tuple[str, str]]:
        return [(b.name, b.updated.isoformat()) for b in self._storage.list_blobs(self.s.bucket, prefix=prefix)]

    def _read(self, key: str) -> bytes:
        return self.bucket.blob(key).download_as_bytes()

    def _presign_key(self, key: str) -> str:
        # Cloud Run has no private key; sign through the IAM signBlob API
        # (needs roles/iam.serviceAccountTokenCreator on our own SA).
        import google.auth
        from google.auth.transport.requests import Request

        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        creds.refresh(Request())
        email = self.s.signer_email or getattr(creds, "service_account_email", None)
        return self.bucket.blob(key).generate_signed_url(
            version="v4",
            expiration=timedelta(seconds=self.s.presign_seconds),
            method="GET",
            service_account_email=email,
            access_token=creds.token,
        )
