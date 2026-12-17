"""Runtime configuration, all from environment variables (set by Terraform)."""

import os
from dataclasses import dataclass, field


def _csv(name: str) -> list[str]:
    return [v.strip() for v in os.environ.get(name, "").split(",") if v.strip()]


@dataclass(frozen=True)
class Settings:
    region: str = field(default_factory=lambda: os.environ.get("AWS_REGION", "us-east-1"))
    public_url: str = field(default_factory=lambda: os.environ.get("MCP_PUBLIC_URL", "http://localhost:8000"))

    # ECS
    cluster: str = field(default_factory=lambda: os.environ.get("ECS_CLUSTER", ""))
    task_family: str = field(default_factory=lambda: os.environ.get("SCAN_TASK_FAMILY", ""))
    capacity_provider: str = field(default_factory=lambda: os.environ.get("SCAN_CAPACITY_PROVIDER", ""))
    subnets: list[str] = field(default_factory=lambda: _csv("SCAN_SUBNETS"))
    security_group: str = field(default_factory=lambda: os.environ.get("SCAN_SECURITY_GROUP", ""))
    log_group: str = field(default_factory=lambda: os.environ.get("SCAN_LOG_GROUP", ""))

    # Reports
    bucket: str = field(default_factory=lambda: os.environ.get("REPORT_BUCKET", ""))
    report_prefix: str = field(default_factory=lambda: os.environ.get("REPORT_PREFIX", "reports").strip("/"))
    presign_seconds: int = field(default_factory=lambda: int(os.environ.get("PRESIGN_SECONDS", "900")))

    # Auth
    token_secret_id: str = field(default_factory=lambda: os.environ.get("TOKEN_SECRET_ID", ""))
    token_cache_seconds: int = field(default_factory=lambda: int(os.environ.get("TOKEN_CACHE_SECONDS", "60")))

    # Scan policy
    allowed_cidrs: list[str] = field(default_factory=lambda: _csv("ALLOWED_TARGET_CIDRS"))
    default_targets: list[str] = field(default_factory=lambda: _csv("DEFAULT_TARGETS"))
    max_target_addresses: int = field(default_factory=lambda: int(os.environ.get("MAX_TARGET_ADDRESSES", "262144")))
