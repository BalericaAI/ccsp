"""AWS operations behind the MCP tools: EC2 for scan hosts, S3 for reports and
live status. Each scan is a fresh EC2 instance launched from a launch template
that runs the Greenbone stack via docker compose and deletes itself when done."""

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

# EC2 instance states that mean a scan is still in progress.
ACTIVE_STATES = {"pending", "running"}
INACTIVE_STATES = ["shutting-down", "stopping", "stopped", "terminated"]
SCANNER_TAG = "OpenvasScanner"


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else value


class ScanBackend:
    def __init__(self, settings: Settings):
        self.s = settings
        cfg = Config(retries={"mode": "standard", "max_attempts": 5})
        self.ec2 = boto3.client("ec2", region_name=settings.region, config=cfg)
        self.s3 = boto3.client(
            "s3",
            region_name=settings.region,
            config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}, retries={"mode": "standard"}),
        )
        self._findings_cache: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()

    # ------------------------------------------------------------------ scans

    def _describe(self, filters: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for page in self.ec2.get_paginator("describe_instances").paginate(Filters=filters):
            for res in page.get("Reservations", []):
                for i in res.get("Instances", []):
                    tags = {t["Key"]: t["Value"] for t in i.get("Tags", [])}
                    out.append(
                        {
                            "task_id": i["InstanceId"],
                            "status": i["State"]["Name"],
                            "requested_by": tags.get("OpenvasRequestedBy"),
                            "started_by": tags.get("OpenvasRequestedBy"),
                            "scan_name": tags.get("OpenvasScanName"),
                            "targets": tags.get("OpenvasTargets"),
                            "launched_at": _iso(i.get("LaunchTime")),
                        }
                    )
        return sorted(out, key=lambda x: x["launched_at"] or "", reverse=True)

    def active_scans(self) -> list[dict[str, Any]]:
        return self._describe(
            [
                {"Name": f"tag:{SCANNER_TAG}", "Values": ["true"]},
                {"Name": "instance-state-name", "Values": list(ACTIVE_STATES)},
            ]
        )

    def recent_stopped(self) -> list[dict[str, Any]]:
        # EC2 keeps terminated instances visible for roughly an hour.
        return self._describe(
            [
                {"Name": f"tag:{SCANNER_TAG}", "Values": ["true"]},
                {"Name": "instance-state-name", "Values": INACTIVE_STATES},
            ]
        )[:10]

    def get_scan(self, task_id: str) -> dict[str, Any] | None:
        found = self._describe([{"Name": "instance-id", "Values": [task_id]}])
        return found[0] if found else None

    def runner_log_tail(self, task_id: str, lines: int = 20) -> list[str]:
        key = f"{self.s.status_prefix}/{task_id}.runner.log"
        try:
            body = self.s3.get_object(Bucket=self.s.bucket, Key=key)["Body"].read().decode("utf-8", "replace")
        except self.s3.exceptions.NoSuchKey:
            return ["(runner has not reported yet; the scan host may still be booting)"]
        except Exception:  # noqa: BLE001 - status is best-effort
            return ["(no runner status available yet)"]
        return body.splitlines()[-lines:]

    def start_scan(self, user: str, targets: list[str], env_overrides: dict[str, str]) -> dict[str, Any]:
        tags = [
            {"Key": SCANNER_TAG, "Value": "true"},
            {"Key": "Name", "Value": f"openvas-scan-{user}"[:255]},
            {"Key": "OpenvasTargets", "Value": ",".join(targets)[:255]},
            {"Key": "OpenvasScanName", "Value": f"mcp-{user}"[:255]},
            {"Key": "OpenvasRequestedBy", "Value": user[:255]},
        ]
        # Map the server's runner-env overrides onto instance tags the VM reads.
        tag_for = {"EXCLUDE_HOSTS": "OpenvasExclude", "PORT_LIST_ID": "OpenvasPortList", "ALIVE_TEST": "OpenvasAliveTest"}
        for env_key, tag_key in tag_for.items():
            val = env_overrides.get(env_key)
            if val:
                tags.append({"Key": tag_key, "Value": str(val)[:255]})

        resp = self.ec2.run_instances(
            LaunchTemplate={"LaunchTemplateId": self.s.launch_template_id, "Version": "$Latest"},
            MinCount=1,
            MaxCount=1,
            SubnetId=self.s.scan_subnet,
            TagSpecifications=[{"ResourceType": "instance", "Tags": tags}],
        )
        inst = resp["Instances"][0]
        return {
            "task_id": inst["InstanceId"],
            "status": inst["State"]["Name"],
            "targets": targets,
            "note": "Scan host is launching. Expect feed loading for 1-3 hours before scanning begins. Check with scan_status.",
        }

    def stop_scan(self, task_id: str, user: str) -> str:
        self.ec2.terminate_instances(InstanceIds=[task_id])
        return "terminated"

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
