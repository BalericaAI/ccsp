"""AWS operations behind the MCP tools: ECS for scans, S3 for reports, Logs for progress."""

from __future__ import annotations

import json
from collections import OrderedDict
from datetime import datetime
from typing import Any

import boto3
from botocore.config import Config

from .config import Settings
from .reports import parse_findings

REPORT_FILES = {
    "xml": ("report.xml", "application/xml"),
    "csv": ("report.csv", "text/csv"),
    "txt": ("report.txt", "text/plain"),
    "summary": ("summary.json", "application/json"),
}

ACTIVE_STATES = {"PROVISIONING", "PENDING", "ACTIVATING", "RUNNING", "DEACTIVATING", "STOPPING", "DEPROVISIONING"}


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else value


class ScanBackend:
    def __init__(self, settings: Settings):
        self.s = settings
        cfg = Config(retries={"mode": "standard", "max_attempts": 5})
        self.ecs = boto3.client("ecs", region_name=settings.region, config=cfg)
        self.logs = boto3.client("logs", region_name=settings.region, config=cfg)
        self.s3 = boto3.client(
            "s3",
            region_name=settings.region,
            config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}, retries={"mode": "standard"}),
        )
        self._findings_cache: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()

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
                    "task_id": t["taskArn"].rsplit("/", 1)[-1],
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

    def recent_stopped(self) -> list[dict[str, Any]]:
        # ECS keeps stopped tasks visible for roughly an hour.
        return self._describe(self._list("STOPPED")[:10])

    def get_scan(self, task_id: str) -> dict[str, Any] | None:
        found = self._describe([task_id])
        return found[0] if found else None

    def runner_log_tail(self, task_id: str, lines: int = 20) -> list[str]:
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

    def stop_scan(self, task_id: str, user: str) -> str:
        resp = self.ecs.stop_task(cluster=self.s.cluster, task=task_id, reason=f"stopped by {user} via MCP"[:255])
        return resp["task"]["desiredStatus"]

    # ------------------------------------------------------------------ reports

    def _run_prefix(self, run_id: str) -> str:
        return f"{self.s.report_prefix}/{run_id[0:4]}/{run_id[4:6]}/{run_id}"

    def list_runs(self, month: str | None, limit: int) -> list[dict[str, Any]]:
        prefix = f"{self.s.report_prefix}/{month.strip('/')}/" if month else f"{self.s.report_prefix}/"
        runs = []
        for page in self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.s.bucket, Prefix=prefix):
            for obj in page.get("Contents", []):
                if obj["Key"].endswith("/summary.json"):
                    runs.append({"run_id": obj["Key"].split("/")[-2], "uploaded": _iso(obj["LastModified"])})
        runs.sort(key=lambda r: r["run_id"], reverse=True)
        return runs[:limit]

    def get_summary(self, run_id: str) -> dict[str, Any]:
        body = self.s3.get_object(Bucket=self.s.bucket, Key=f"{self._run_prefix(run_id)}/summary.json")["Body"]
        return json.loads(body.read())

    def presign(self, run_id: str, formats: list[str]) -> dict[str, str]:
        urls = {}
        for fmt in formats:
            name, _ = REPORT_FILES[fmt]
            urls[name] = self.s3.generate_presigned_url(
                "get_object",
                Params={"Bucket": self.s.bucket, "Key": f"{self._run_prefix(run_id)}/{name}"},
                ExpiresIn=self.s.presign_seconds,
            )
        return urls

    def findings(self, run_id: str) -> list[dict[str, Any]]:
        if run_id in self._findings_cache:
            self._findings_cache.move_to_end(run_id)
            return self._findings_cache[run_id]
        body = self.s3.get_object(Bucket=self.s.bucket, Key=f"{self._run_prefix(run_id)}/report.xml")["Body"]
        parsed = parse_findings(body.read())
        self._findings_cache[run_id] = parsed
        while len(self._findings_cache) > 3:
            self._findings_cache.popitem(last=False)
        return parsed
