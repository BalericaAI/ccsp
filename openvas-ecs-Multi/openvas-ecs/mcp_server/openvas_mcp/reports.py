"""Parse Greenbone XML reports into compact findings."""

from __future__ import annotations

from typing import Any

from lxml import etree

# Report files can be large; disable entity resolution and network access.
_PARSER = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True, load_dtd=False)


def parse_findings(xml_bytes: bytes) -> list[dict[str, Any]]:
    root = etree.fromstring(xml_bytes, parser=_PARSER)
    findings = []
    for r in root.iterfind(".//results/result"):
        nvt = r.find("nvt")
        cves: list[str] = []
        if nvt is not None:
            cves = [ref.get("id") for ref in nvt.iterfind("refs/ref") if ref.get("type") == "cve"]
            if not cves:  # older report schema
                legacy = (nvt.findtext("cve") or "").strip()
                if legacy and legacy.upper() != "NOCVE":
                    cves = [c.strip() for c in legacy.split(",") if c.strip()]
        try:
            severity = float(r.findtext("severity") or 0)
        except ValueError:
            severity = 0.0
        findings.append(
            {
                "host": (r.findtext("host") or "").strip(),
                "port": r.findtext("port"),
                "name": r.findtext("name"),
                "severity": severity,
                "threat": r.findtext("threat"),
                "qod": r.findtext("qod/value"),
                "oid": nvt.get("oid") if nvt is not None else None,
                "cves": cves,
                "solution": (nvt.findtext("solution") if nvt is not None else None),
                "detail": (r.findtext("description") or "")[:1500],
            }
        )
    findings.sort(key=lambda f: f["severity"], reverse=True)
    return findings


def filter_findings(
    findings: list[dict[str, Any]],
    min_severity: float = 0.0,
    host: str | None = None,
    text: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    needle = (text or "").lower()
    out = []
    for f in findings:
        if f["severity"] < min_severity:
            continue
        if host and f["host"] != host:
            continue
        if needle and needle not in (f["name"] or "").lower() and not any(needle in c.lower() for c in f["cves"]):
            continue
        out.append(f)
        if len(out) >= limit:
            break
    return out
