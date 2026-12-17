import asyncio
import json

import pytest

from openvas_mcp.auth import ROLE_SCOPES, StaticTokenVerifier, TokenStore, hash_token, new_token, parse_store
from openvas_mcp.policy import PolicyError, check_run_id, check_task_id, parse_networks, validate_targets
from openvas_mcp.reports import filter_findings, parse_findings

ALLOWED = parse_networks(["10.10.0.0/16", "10.20.0.0/16"])


def test_targets_inside_allowlist_are_normalized():
    assert validate_targets(["10.10.5.0/24", "10.20.1.7"], ALLOWED, 100000) == ["10.10.5.0/24", "10.20.1.7/32"]


@pytest.mark.parametrize("bad", ["8.8.8.8", "10.0.0.0/8", "host.internal", "10.10.0.1-10.10.0.9", "0.0.0.0/0"])
def test_targets_outside_or_unparseable_are_rejected(bad):
    with pytest.raises(PolicyError):
        validate_targets([bad], ALLOWED, 10**9)


def test_address_cap():
    with pytest.raises(PolicyError, match="limit"):
        validate_targets(["10.10.0.0/16", "10.20.0.0/16"], ALLOWED, 70000)


def test_empty_allowlist_refuses():
    with pytest.raises(PolicyError):
        validate_targets(["10.10.0.1"], [], 10)


def test_ids():
    assert check_run_id("20261201T080000Z")
    assert check_task_id("arn:aws:ecs:us-east-1:1:task/c/" + "a" * 32) == "a" * 32
    for bad in ["../etc", "2026", "20261201T080000Z/../x"]:
        with pytest.raises(PolicyError):
            check_run_id(bad)


def _store(users):
    raw = json.dumps({"users": users})
    return TokenStore(lambda: raw, ttl=60)


def test_token_lookup_and_roles():
    op, view = new_token(), new_token()
    store = _store(
        {
            "alice": {"sha256": hash_token(op), "role": "operator"},
            "bob": {"sha256": hash_token(view), "role": "viewer"},
            "eve": {"sha256": "short", "role": "operator"},
            "mallory": {"sha256": hash_token("ovm_x"), "role": "root"},
        }
    )
    assert store.lookup(op)["user"] == "alice"
    assert store.lookup(view)["role"] == "viewer"
    assert store.lookup("ovm_x") is None  # unknown role skipped
    assert store.lookup("nope") is None
    assert store.lookup(new_token()) is None

    tok = asyncio.run(StaticTokenVerifier(store).verify_token(view))
    assert tok.client_id == "bob" and "scans:write" not in tok.scopes
    assert tok.token == "redacted"


def test_parse_store_tolerates_empty():
    assert parse_store(None) == {}
    assert parse_store('{"users": {}}') == {}
    assert set(ROLE_SCOPES) == {"viewer", "operator"}


REPORT = b"""<?xml version="1.0"?>
<report><report><results>
 <result><host>10.10.0.5</host><port>443/tcp</port><name>Weak TLS</name><severity>5.0</severity><threat>Medium</threat>
   <nvt oid="1.2.3"><refs><ref type="cve" id="CVE-2020-0001"/></refs><solution>Upgrade</solution></nvt></result>
 <result><host>10.10.0.6</host><port>22/tcp</port><name>Old OpenSSH</name><severity>9.8</severity><threat>High</threat>
   <nvt oid="1.2.4"><cve>CVE-2024-6387</cve></nvt></result>
</results></report></report>"""


def test_findings_parse_and_filter():
    f = parse_findings(REPORT)
    assert [x["severity"] for x in f] == [9.8, 5.0]
    assert f[0]["cves"] == ["CVE-2024-6387"] and f[1]["cves"] == ["CVE-2020-0001"]
    assert len(filter_findings(f, 7.0)) == 1
    assert filter_findings(f, 0, text="cve-2020")[0]["host"] == "10.10.0.5"
    assert filter_findings(f, 0, host="10.10.0.9") == []


def test_xml_entities_not_expanded():
    evil = b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY x SYSTEM "file:///etc/passwd">]><report><results><result><host>&x;</host></result></results></report>'
    f = parse_findings(evil)
    assert "root:" not in f[0]["host"]
