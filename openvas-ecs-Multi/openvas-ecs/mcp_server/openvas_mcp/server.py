"""OpenVAS MCP server (Streamable HTTP, bearer-token auth).

Run: python -m openvas_mcp.server   (listens on 0.0.0.0:8000, MCP at /mcp)
"""

from __future__ import annotations

import logging
import os
from typing import Any, Literal

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import JSONResponse

from .auth import StaticTokenVerifier, TokenStore, secrets_manager_loader
from .config import Settings
from .policy import PolicyError, check_run_id, parse_networks, validate_targets
from .reports import filter_findings

log = logging.getLogger("openvas_mcp")
audit = logging.getLogger("openvas_mcp.audit")

PORT_LISTS = {
    "all_tcp": "33d0cd82-57c6-11e1-8ed1-406186ea4fc5",  # All IANA assigned TCP
    "tcp_and_top100_udp": "730ef368-57e2-11e1-a90f-406186ea4fc5",  # All TCP and Nmap top 100 UDP
}
AliveTest = Literal[
    "ICMP & TCP-ACK Service Ping",
    "TCP-ACK Service Ping",
    "ICMP Ping",
    "Consider Alive",
]

INSTRUCTIONS = """\
Controls an OpenVAS (Greenbone) vulnerability scanner that runs on demand in the cloud (AWS or GCP).

Typical flow:
1. list_allowed_ranges, to see what may be scanned.
2. start_scan. The scan host boots, then spends 1-3 hours loading vulnerability
   feeds before scanning, so a run takes hours. Only one scan runs at a time.
3. scan_status, to check progress. Don't poll it in a tight loop; checking
   every 15-30 minutes, or when the user asks, is enough.
4. list_reports, then get_report_summary or query_findings to analyse results.
5. download_report, to save the report files on the user's computer. Run the
   returned shell command with your Bash tool so files land in
   ~/Desktop/OpenVAS-Reports/<run_id>/ (on Windows, use the PowerShell command).
   The links expire after a few minutes, so run it straight away and don't
   paste the links into chat or files.

Reports contain vulnerability details about internal systems. Treat them as
confidential.
"""


def _settings_networks(settings: Settings):
    return parse_networks(settings.allowed_cidrs)


def build_server(settings: Settings, backend: Any, store: TokenStore) -> MCPServer:
    allowed = _settings_networks(settings)
    base = settings.public_url.rstrip("/")

    server = MCPServer(
        name="openvas",
        instructions=INSTRUCTIONS,
        token_verifier=StaticTokenVerifier(store),
        auth=AuthSettings(
            issuer_url=base,
            resource_server_url=f"{base}/mcp",
            required_scopes=["scans:read"],
            # Static opaque tokens: there is no audience to check.
            validate_token_resource=False,
        ),
    )

    def caller(scope: str) -> str:
        token = get_access_token()
        if token is None:  # fail closed
            raise ToolError("not authenticated")
        if scope not in token.scopes:
            role = (token.claims or {}).get("role", "?")
            raise ToolError(f"user {token.client_id} (role {role}) is not allowed to do this ({scope})")
        return token.client_id

    def audit_log(user: str, action: str, **fields: Any) -> None:
        audit.info("user=%s action=%s %s", user, action, " ".join(f"{k}={v}" for k, v in fields.items()))

    read_only = ToolAnnotations(readOnlyHint=True, openWorldHint=False)

    @server.custom_route("/healthz", methods=["GET"])
    async def healthz(_: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    @server.tool(annotations=read_only)
    def whoami() -> dict[str, Any]:
        """Show who you are authenticated as and what you may do."""
        token = get_access_token()
        if token is None:
            raise ToolError("not authenticated")
        return {"user": token.client_id, "role": (token.claims or {}).get("role"), "scopes": token.scopes}

    @server.tool(annotations=read_only)
    def list_allowed_ranges() -> dict[str, Any]:
        """List the network ranges this scanner is allowed to scan, and the default targets used by the monthly scan."""
        caller("scans:read")
        return {
            "allowed_ranges": [str(n) for n in allowed],
            "default_targets": settings.default_targets,
            "max_addresses_per_scan": settings.max_target_addresses,
            "port_lists": list(PORT_LISTS),
        }

    @server.tool(annotations=ToolAnnotations(destructiveHint=False, openWorldHint=True))
    def start_scan(
        targets: list[str] | None = None,
        exclude: list[str] | None = None,
        port_list: Literal["all_tcp", "tcp_and_top100_udp"] = "all_tcp",
        alive_test: AliveTest = "ICMP & TCP-ACK Service Ping",
    ) -> dict[str, Any]:
        """Start a vulnerability scan. Requires the operator role.

        targets: IPs or CIDRs inside the allowed ranges. Omit to scan the default targets.
        exclude: IPs or CIDRs to skip.
        port_list: all_tcp (default) or tcp_and_top100_udp (slower).
        alive_test: how hosts are detected. "Consider Alive" finds hosts that block pings, but is slow on large, sparse ranges.

        Only one scan can run at a time. A run takes hours (host boot, then 1-3 h of feed loading, then the scan).
        """
        user = caller("scans:write")
        chosen = validate_targets(targets or settings.default_targets, allowed, settings.max_target_addresses)
        excluded = validate_targets(exclude, allowed, settings.max_target_addresses) if exclude else []

        active = backend.active_scans()
        if active:
            raise PolicyError(
                f"a scan is already running ({active[0]['scan_id']}, requested by "
                f"{active[0].get('requested_by') or active[0].get('started_by')}). Wait for it or stop it first."
            )

        task = backend.start_scan(
            user,
            chosen,
            {
                "EXCLUDE_HOSTS": ",".join(excluded),
                "PORT_LIST_ID": PORT_LISTS[port_list],
                "ALIVE_TEST": alive_test,
            },
        )
        audit_log(user, "start_scan", scan=task["scan_id"], targets=",".join(chosen), excluded=",".join(excluded))
        return {
            "scan_id": task["scan_id"],
            "status": task["status"],
            "targets": chosen,
            "excluded": excluded,
            "note": "Scan host is starting. Expect feed loading for 1-3 hours before scanning begins. Check with scan_status.",
        }

    @server.tool(annotations=read_only)
    def scan_status(scan_id: str | None = None, log_lines: int = 15) -> dict[str, Any]:
        """Show running scans (or one scan by scan_id) with the runner's latest log lines, plus recently finished scans."""
        caller("scans:read")
        log_lines = max(1, min(log_lines, 100))
        if scan_id:
            sid = backend.validate_scan_id(scan_id)
            scan = backend.get_scan(sid)
            if scan is None:
                raise PolicyError("no such scan (it may have finished long ago; check list_reports)")
            return {"scan": scan, "runner_log": backend.recent_log(sid, log_lines)}
        active = backend.active_scans()
        return {
            "active": [{**t, "runner_log": backend.recent_log(t["scan_id"], log_lines)} for t in active],
            "recently_finished": backend.recent_finished(),
            "hint": "exit code 0 = done, 2 = stopped or partial (report still uploaded), 1 = failed",
        }

    @server.tool(annotations=ToolAnnotations(destructiveHint=True, openWorldHint=False))
    def stop_scan(scan_id: str, force: bool = False) -> dict[str, Any]:
        """Stop a running scan. Requires the operator role.

        By default the runner stops OpenVAS cleanly and uploads a partial report (can take several minutes).
        force=true kills the scan host immediately with no report. Use it only if a graceful stop is stuck.
        """
        user = caller("scans:write")
        sid = backend.validate_scan_id(scan_id)
        status = backend.stop_scan(sid, user, force)
        audit_log(user, "stop_scan", scan=sid, force=force)
        return {"scan_id": sid, "result": status}

    @server.tool(annotations=read_only)
    def list_reports(month: str | None = None, limit: int = 12) -> dict[str, Any]:
        """List completed scan runs, newest first. month: optional "YYYY/MM" filter."""
        caller("reports:read")
        if month and not (len(month) == 7 and month[4] == "/" and month.replace("/", "").isdigit()):
            raise PolicyError('month must look like "2026/12"')
        return {"runs": backend.list_runs(month, max(1, min(limit, 100)))}

    @server.tool(annotations=read_only)
    def get_report_summary(run_id: str) -> dict[str, Any]:
        """Get a run's summary: status, targets, counts by threat level and the top 25 findings."""
        user = caller("reports:read")
        rid = check_run_id(run_id)
        audit_log(user, "get_report_summary", run=rid)
        return backend.get_summary(rid)

    @server.tool(annotations=read_only)
    def query_findings(
        run_id: str,
        min_severity: float = 7.0,
        host: str | None = None,
        search: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Search a run's findings. min_severity uses CVSS (7.0+ = High, 9.0+ = Critical). Filter by exact host IP, or by search text matched against the finding name or a CVE id."""
        user = caller("reports:read")
        rid = check_run_id(run_id)
        rows = filter_findings(backend.findings(rid), min_severity, host, search, max(1, min(limit, 200)))
        audit_log(user, "query_findings", run=rid, returned=len(rows))
        return {"run_id": rid, "count": len(rows), "findings": rows}

    @server.tool(annotations=read_only)
    def download_report(
        run_id: str,
        formats: list[Literal["xml", "csv", "txt", "summary"]] | None = None,
    ) -> dict[str, Any]:
        """Get short-lived links for a run's report files, plus a ready-made command that saves them to the user's Desktop.

        Run the command with your Bash tool straight away (use the PowerShell command on Windows).
        Don't repeat the links in chat or write them into files.
        """
        user = caller("reports:read")
        rid = check_run_id(run_id)
        fmts = list(dict.fromkeys(formats or ["csv", "xml", "summary"]))
        urls = backend.presign(rid, fmts)
        audit_log(user, "download_report", run=rid, formats=",".join(fmts))

        posix_dir = f"$HOME/Desktop/OpenVAS-Reports/{rid}"
        posix = [f'mkdir -p "{posix_dir}"'] + [
            f"curl -fsSL -o \"{posix_dir}/{name}\" '{url}'" for name, url in urls.items()
        ]
        ps = [
            f"$d = Join-Path ([Environment]::GetFolderPath('Desktop')) 'OpenVAS-Reports\\{rid}'",
            "New-Item -ItemType Directory -Force -Path $d | Out-Null",
        ] + [f"Invoke-WebRequest -Uri '{url}' -OutFile (Join-Path $d '{name}')" for name, url in urls.items()]
        return {
            "run_id": rid,
            "expires_in_seconds": settings.presign_seconds,
            "save_to": f"~/Desktop/OpenVAS-Reports/{rid}/",
            "files": list(urls),
            "macos_linux_command": " && ".join(posix),
            "windows_powershell_command": "; ".join(ps),
        }

    return server


def create_app():
    settings = Settings()
    if settings.cloud == "gcp":
        from .auth import secret_manager_loader
        from .backends.gcp import GcpBackend

        loader, backend = secret_manager_loader(settings.token_secret_id), GcpBackend(settings)
    elif settings.cloud == "aws":
        from .backends.aws import AwsBackend

        loader, backend = secrets_manager_loader(settings.token_secret_id, settings.region), AwsBackend(settings)
    else:
        raise SystemExit(f"CLOUD must be aws or gcp, not {settings.cloud!r}")
    store = TokenStore(loader, ttl=settings.token_cache_seconds)
    server = build_server(settings, backend, store)
    return server.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0")  # noqa: S104 - container behind ALB


def main() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    uvicorn.run(
        create_app(),
        host="0.0.0.0",  # noqa: S104 - container behind ALB
        port=int(os.environ.get("PORT", "8000")),
        proxy_headers=True,
        forwarded_allow_ips="*",  # only the ALB can reach the task (security group)
        log_level="info",
    )


if __name__ == "__main__":
    main()
