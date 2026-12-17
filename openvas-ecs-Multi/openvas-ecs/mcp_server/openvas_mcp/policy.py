"""Scan target policy: users may only scan inside the configured allowlist."""

from __future__ import annotations

import ipaddress
import re

from mcp.server.mcpserver.exceptions import ToolError

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

RUN_ID_RE = re.compile(r"^\d{8}T\d{6}Z$")
TASK_ID_RE = re.compile(r"^[0-9a-f]{32}$")


class PolicyError(ToolError):
    """Request rejected by policy. Message is safe to show the user."""


def parse_networks(values: list[str]) -> list[IPNetwork]:
    nets = []
    for v in values:
        try:
            nets.append(ipaddress.ip_network(v.strip(), strict=False))
        except ValueError as exc:
            raise PolicyError(f"invalid network {v!r}: {exc}") from None
    return nets


def validate_targets(
    requested: list[str],
    allowed: list[IPNetwork],
    max_addresses: int,
) -> list[str]:
    """Return normalized CIDRs, or raise PolicyError.

    Only literal IPs/CIDRs are accepted. Hostnames and dash ranges are refused
    because they can't be checked against the allowlist before the scan starts.
    """
    if not allowed:
        raise PolicyError("no ALLOWED_TARGET_CIDRS configured on the server; refusing to scan")
    if not requested:
        raise PolicyError("no targets given")
    if len(requested) > 256:
        raise PolicyError("too many target entries (max 256)")

    out: list[str] = []
    total = 0
    for raw in requested:
        value = raw.strip()
        if not value:
            continue
        try:
            net = ipaddress.ip_network(value, strict=False)
        except ValueError:
            raise PolicyError(
                f"{value!r} is not an IP address or CIDR (hostnames and ranges are not accepted)"
            ) from None
        if not any(net.version == a.version and net.subnet_of(a) for a in allowed):
            raise PolicyError(f"{net} is outside the allowed scan ranges")
        total += net.num_addresses
        if total > max_addresses:
            raise PolicyError(f"targets exceed the limit of {max_addresses} addresses")
        out.append(str(net))
    if not out:
        raise PolicyError("no targets given")
    return out


def check_run_id(run_id: str) -> str:
    if not RUN_ID_RE.match(run_id or ""):
        raise PolicyError("run_id must look like 20261201T080000Z (see list_reports)")
    return run_id


def check_task_id(task_id: str) -> str:
    tid = (task_id or "").rsplit("/", 1)[-1]
    if not TASK_ID_RE.match(tid):
        raise PolicyError("task_id must be a 32-character ECS task id (see scan_status)")
    return tid
