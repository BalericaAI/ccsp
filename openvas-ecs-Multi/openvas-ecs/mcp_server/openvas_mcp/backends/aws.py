"""AWS backend: ECS RunTask for scans, S3 for reports, CloudWatch Logs for progress."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import boto3
from botocore.config import Config

from ..config import Settings
from ..policy import check_task_id
from .base import ScanBackend

ACTIVE_STATES = {"PROVISIONING", "PENDING", "ACTIVATING", "RUNNING", "DEACTIVATING", "STOPPING", "DEPROVISIONING"}


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else value


class AwsBackend(ScanBackend):
    scan_id_hint = "32-character ECS task id"

    def __init__(self, settings: Settings):
        super().__init__()
        self.s = settings
        self.report_prefix = settings.report_prefix
        cfg = Config(retries={"mode": "standard", "max_attempts": 5})
        self.ecs = boto3.client("ecs", region_name=settings.region, config=cfg)
        self.logs = boto3.client("logs", region_name=settings.region, config=cfg)
        self.s3 = boto3.client(
            "s3",
            region_name=settings.region,
            config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}, retries={"mode": "standard"}),
        )

    # ------------------------------------------------------------------ scans

    def _describe(self, arns: list[str]) -> list[dict[str, Any]]:
        if not arns:
            return []
        tasks = self.ecs.describe_tasks(cluster=self.s.cluster, tasks=arns, include=["TAGS"])["tasks"]
        out = []
        for t in tasks:
            runner = next((c for c in t.get("containers", []) if c["name"] == "runner"), {})
            tags = {x["key"]: x["value"] for x in t.get("tags", [])}
            out.append(
                {
                    "scan_id": t["taskArn"].rsplit("/", 1)[-1],
                    "status": t.get("lastStatus"),
                    "desired_status": t.get("desiredStatus"),
                    "started_by": t.get("startedBy"),
                    "requested_by": tags.get("RequestedBy"),
                    "created_at": _iso(t.get("createdAt")),
                    "started_at": _iso(t.get("startedAt")),
                    "stopped_at": _iso(t.get("stoppedAt")),
                    "stopped_reason": t.get("stoppedReason"),
                    "runner_status": runner.get("lastStatus"),
                    "runner_exit_code": runner.get("exitCode"),
                }
            )
        return sorted(out, key=lambda x: x["created_at"] or "", reverse=True)

    def _list(self, desired: str) -> list[str]:
        return self.ecs.list_tasks(cluster=self.s.cluster, family=self.s.task_family, desiredStatus=desired)["taskArns"]

    def active_scans(self) -> list[dict[str, Any]]:
        return [t for t in self._describe(self._list("RUNNING")) if t["status"] in ACTIVE_STATES]

    def validate_scan_id(self, scan_id: str) -> str:
        return check_task_id(scan_id)

    def recent_finished(self) -> list[dict[str, Any]]:
        # ECS keeps stopped tasks visible for roughly an hour.
        return self._describe(self._list("STOPPED")[:10])

    def get_scan(self, task_id: str) -> dict[str, Any] | None:
        found = self._describe([task_id])
        return found[0] if found else None

    def recent_log(self, task_id: str, lines: int = 20) -> list[str]:
        try:
            resp = self.logs.get_log_events(
                logGroupName=self.s.log_group,
                logStreamName=f"runner/runner/{task_id}",
                limit=lines,
                startFromHead=False,
            )
        except self.logs.exceptions.ResourceNotFoundException:
            return ["(runner has not logged yet; the scan host may still be starting)"]
        return [e["message"].rstrip() for e in resp.get("events", [])]

    def start_scan(self, user: str, targets: list[str], env_overrides: dict[str, str]) -> dict[str, Any]:
        env = {"TARGETS": ",".join(targets), "REQUESTED_BY": user, "SCAN_NAME": f"mcp-{user}", **env_overrides}
        resp = self.ecs.run_task(
            cluster=self.s.cluster,
            taskDefinition=self.s.task_family,
            capacityProviderStrategy=[{"capacityProvider": self.s.capacity_provider, "weight": 1, "base": 1}],
            networkConfiguration={
                "awsvpcConfiguration": {
                    "subnets": self.s.subnets,
                    "securityGroups": [self.s.security_group],
                    "assignPublicIp": "DISABLED",
                }
            },
            overrides={
                "containerOverrides": [
                    {"name": "runner", "environment": [{"name": k, "value": v} for k, v in env.items()]}
                ]
            },
            startedBy=f"mcp:{user}"[:36],
            tags=[{"key": "RequestedBy", "value": user[:256]}],
            propagateTags="TASK_DEFINITION",
            enableExecuteCommand=True,
        )
        if resp.get("failures") or not resp.get("tasks"):
            raise RuntimeError(f"ECS RunTask failed: {resp.get('failures')}")
        return self._describe([resp["tasks"][0]["taskArn"]])[0]

    def stop_scan(self, task_id: str, user: str, force: bool = False) -> str:
        # SIGTERM -> runner stops OpenVAS and uploads a partial report (stopTimeout 15 min).
        resp = self.ecs.stop_task(cluster=self.s.cluster, task=task_id, reason=f"stopped by {user} via MCP"[:255])
        return resp["task"]["desiredStatus"]

    # ------------------------------------------------------------------ storage primitives

    def _list_keys(self, prefix: str) -> list[tuple[str, str]]:
        out = []
        for page in self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.s.bucket, Prefix=prefix):
            out += [(o["Key"], _iso(o["LastModified"])) for o in page.get("Contents", [])]
        return out

    def _read(self, key: str) -> bytes:
        return self.s3.get_object(Bucket=self.s.bucket, Key=key)["Body"].read()

    def _presign_key(self, key: str) -> str:
        return self.s3.generate_presigned_url(
            "get_object", Params={"Bucket": self.s.bucket, "Key": key}, ExpiresIn=self.s.presign_seconds
        )
