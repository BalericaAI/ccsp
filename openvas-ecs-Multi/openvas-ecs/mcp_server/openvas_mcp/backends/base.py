"""Backend interface the MCP tools call. One implementation per cloud."""

from __future__ import annotations

import json
import threading
from abc import ABC, abstractmethod
from collections import OrderedDict
from typing import Any

from ..reports import parse_findings

REPORT_FILES = {
    "xml": ("report.xml", "application/xml"),
    "csv": ("report.csv", "text/csv"),
    "txt": ("report.txt", "text/plain"),
    "summary": ("summary.json", "application/json"),
}


class ScanBackend(ABC):
    """Scans (start/stop/status) + reports (list/read/presign).

    Reports are laid out identically on every cloud:
        <report_prefix>/YYYY/MM/<run_id>/{report.xml,report.csv,report.txt,summary.json}
    with run_id like 20261201T080000Z (the scan's start time, UTC).
    """

    report_prefix = "reports"
    scan_id_hint = ""

    def __init__(self) -> None:
        self._findings_cache: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()
        self._cache_lock = threading.Lock()

    # ---------------------------------------------------------------- scans

    @abstractmethod
    def validate_scan_id(self, scan_id: str) -> str: ...

    @abstractmethod
    def active_scans(self) -> list[dict[str, Any]]: ...

    @abstractmethod
    def recent_finished(self) -> list[dict[str, Any]]: ...

    @abstractmethod
    def get_scan(self, scan_id: str) -> dict[str, Any] | None: ...

    @abstractmethod
    def recent_log(self, scan_id: str, lines: int) -> list[str]: ...

    @abstractmethod
    def start_scan(self, user: str, targets: list[str], env: dict[str, str]) -> dict[str, Any]: ...

    @abstractmethod
    def stop_scan(self, scan_id: str, user: str, force: bool) -> str: ...

    # ---------------------------------------------------------------- storage primitives

    @abstractmethod
    def _list_keys(self, prefix: str) -> list[tuple[str, str]]:
        """[(key, last_modified_iso)] under prefix."""

    @abstractmethod
    def _read(self, key: str) -> bytes: ...

    @abstractmethod
    def _presign_key(self, key: str) -> str: ...

    # ---------------------------------------------------------------- reports (shared)

    def _run_prefix(self, run_id: str) -> str:
        return f"{self.report_prefix}/{run_id[0:4]}/{run_id[4:6]}/{run_id}"

    def list_runs(self, month: str | None, limit: int) -> list[dict[str, Any]]:
        prefix = f"{self.report_prefix}/{month.strip('/')}/" if month else f"{self.report_prefix}/"
        runs = [
            {"run_id": key.split("/")[-2], "uploaded": modified}
            for key, modified in self._list_keys(prefix)
            if key.endswith("/summary.json")
        ]
        runs.sort(key=lambda r: r["run_id"], reverse=True)
        return runs[:limit]

    def get_summary(self, run_id: str) -> dict[str, Any]:
        return json.loads(self._read(f"{self._run_prefix(run_id)}/summary.json"))

    def presign(self, run_id: str, formats: list[str]) -> dict[str, str]:
        return {
            REPORT_FILES[f][0]: self._presign_key(f"{self._run_prefix(run_id)}/{REPORT_FILES[f][0]}") for f in formats
        }

    def findings(self, run_id: str) -> list[dict[str, Any]]:
        with self._cache_lock:
            if run_id in self._findings_cache:
                self._findings_cache.move_to_end(run_id)
                return self._findings_cache[run_id]
        parsed = parse_findings(self._read(f"{self._run_prefix(run_id)}/report.xml"))
        with self._cache_lock:
            self._findings_cache[run_id] = parsed
            while len(self._findings_cache) > 3:
                self._findings_cache.popitem(last=False)
        return parsed
