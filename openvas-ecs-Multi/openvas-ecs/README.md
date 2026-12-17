# OpenVAS scanner for AWS and GCP, driven from Claude Code

Greenbone Community Edition (OpenVAS) runs on demand, with no GUI, in **AWS** (ECS) and/or **GCP** (Compute Engine). Each cloud has a **remote MCP server** that authorised Claude Code users connect to. They can start scans, follow progress, analyse findings, and save reports to their **Desktop**. Reports are kept in the cloud's object store (S3 / GCS). Everything ships through **GitHub Actions**.

The two clouds share the scan runner, the MCP server code, the report format and the user experience. Only the infrastructure differs.

## Repository layout

| Path | What |
|---|---|
| `runner/` | Drives a scan through gvmd, then uploads reports to `s3://` or `gs://` (one image for both clouds) |
| `mcp_server/` | Remote MCP server (Python, MCP SDK 2.x, Streamable HTTP): shared tools plus an AWS and a GCP backend, with tests |
| `aws/` | `bootstrap/`, `terraform/` and `scanctl` for AWS: ECS-on-EC2 scan task, Fargate MCP behind an ALB ([README](aws/README.md)) |
| `gcp/` | `bootstrap/`, `terraform/` and `scanctl` for GCP: self-deleting Compute Engine VM, Cloud Run MCP ([README](gcp/README.md)) |
| `.github/workflows/` | `ci.yml` (PRs), `deploy-aws.yml`, `deploy-gcp.yml` |
| `.mcp.json` | Claude Code project config for both servers (tokens come from env vars) |

Each cloud is optional: its plan and deploy jobs are skipped until its GitHub variables exist.

## MCP tools (same on both clouds)

| Tool | Role | What it does |
|---|---|---|
| `whoami` | any | Who you're authenticated as |
| `list_allowed_ranges` | any | Ranges you may scan, default targets |
| `start_scan` | operator | Start a scan. Targets are checked against the allowlist; one scan at a time |
| `scan_status` | any | Active and recent scans: phase, progress, the runner's latest log lines |
| `stop_scan` | operator | Graceful stop with a partial report (`force=true` kills it with no report) |
| `list_reports` | any | Completed runs |
| `get_report_summary` | any | Counts by threat level, top 25 findings |
| `query_findings` | any | Filter findings by CVSS, host, name or CVE |
| `download_report` | any | Short-lived links + a command Claude runs to save files to `~/Desktop/OpenVAS-Reports/<run_id>/` (macOS/Linux/Windows) |

**Authentication:**
- Each user gets a random bearer token. Only its SHA-256 hash is stored (Secrets Manager / Secret Manager), and it maps to a role (`viewer` or `operator`).
- Admins manage users with `aws/scanctl mcp-user …` or `gcp/scanctl mcp-user …`. Revocation takes effect within about a minute.
- Every call is audit-logged with the user name. Users need no cloud credentials.

**Guardrails:** the server only accepts literal IPs/CIDRs inside `allowed_target_cidrs`. It also caps the number of addresses per scan and allows one concurrent scan per cloud.

> **Data handling:** when users ask Claude to summarise findings, report contents pass through Claude. Check that this fits your organisation's policy for vulnerability data. `download_report` keeps raw files out of the conversation: only the links pass through, and files go straight from storage to disk.

## Connecting Claude Code (each user)

An admin runs `aws/scanctl mcp-user add NAME [viewer|operator]` or the `gcp/` equivalent. The output shows the token once, together with the exact command for that user. Either:

```bash
# CLI (stored in the user's ~/.claude.json)
claude mcp add --transport http --scope user openvas-gcp https://<mcp-url>/mcp \
  --header "Authorization: Bearer ovm_…"
```

or use the committed `.mcp.json` from a clone of this repo, with env vars:

```bash
export OPENVAS_GCP_MCP_URL=https://<gcp-mcp-url>   OPENVAS_GCP_MCP_TOKEN=ovm_…
export OPENVAS_MCP_URL=https://<aws-mcp-url>       OPENVAS_MCP_TOKEN=ovm_…
claude    # approve the project MCP servers when prompted
```

Then just ask:
- *"Scan 10.10.5.0/24 on GCP"*
- *"How's the scan going?"*
- *"What critical findings did last month's scan have on 10.10.5.17?"*
- *"Download the latest report to my Desktop."*

## Pipeline

- **`ci.yml`** (every PR, and before each deploy):
  - Ruff + pytest for the MCP server (auth, roles, allowlist, report parsing, HTTP end-to-end, GCP backend against fakes).
  - Docker builds with a Trivy scan that **fails on fixable HIGH/CRITICAL**.
  - A Trivy IaC scan (report-only until triaged).
  - `terraform fmt`.
  - Read-only `plan` per configured cloud, posted as one PR comment per cloud.
- **`deploy-aws.yml` / `deploy-gcp.yml`** (push to `main` touching that cloud, `runner/` or `mcp_server/`; or manual):
  1. Reuse CI.
  2. **Wait for environment approval** (`production` / `production-gcp`).
  3. Push images tagged with the commit SHA (immutable).
  4. Terraform plan → apply, then a health check.
- **CI authentication:** GitHub OIDC only, with no stored cloud keys. The plan identities are read-only and can't read reports or secrets. The deploy identities can only be used from the protected environments.
- **Dependabot** keeps actions, pip, Docker base images and Terraform providers current. Pin third-party actions to commit SHAs if your policy requires it.

Setup for each cloud (bootstrap, GitHub variables, prerequisites, first users) is in [aws/README.md](aws/README.md) and [gcp/README.md](gcp/README.md).
