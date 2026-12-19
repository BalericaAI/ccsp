# OpenVAS on ECS: scheduled + on-demand internal scans, driven from Claude Code

> **📚 Class materials**
>
> Shareable web pages (hand these to students):
> - 🛡️ **[OpenVAS deployment reference](https://claude.ai/code/artifact/e99f7444-38f4-42a3-b5da-56ffa8532f0c)** — both clouds, the pipeline, and the build lessons
> - 🔐 **[Governing OpenVAS with Microsoft Entra ID](https://claude.ai/code/artifact/e4bf8d4b-b6b7-468a-a691-d0ed15dd1edf)** — identity-governed access, step by step
>
> Full source in the repo: [`docs/CLASS-GUIDE.md`](docs/CLASS-GUIDE.md) (both AWS and GCP,
> with the real-world lessons from building it) and
> [`docs/ENTRA-ID-INTEGRATION.md`](docs/ENTRA-ID-INTEGRATION.md) (governing access with
> Microsoft Entra ID).
>
> **Architecture note:** the scan host is now a **self-deleting EC2 instance running the full
> Greenbone `docker compose` stack** — not an ECS task. ECS caps a task at 10 containers but
> Greenbone has 15, so the scan ran as Docker-on-EC2 instead (see the guide's "Lessons" section).
> The MCP server is still a Fargate service behind an ALB.

Greenbone Community Edition (OpenVAS) runs as an **on-demand EC2 instance** (Docker Compose, no GUI) that is created per scan and deletes itself when done. It is controlled through a **remote MCP server** that any authorised Claude Code user can connect to. Reports land in **S3**, and Claude Code saves them to the user's **Desktop**. Everything is deployed by a **GitHub Actions** pipeline.

```
 Claude Code users ──HTTPS + bearer token──► ALB ──► MCP server (Fargate, always on, roughly $25-30/mo incl. ALB)
                                                        │ ec2:RunInstances / TerminateInstances, S3 read, status tail
 EventBridge (monthly) ─────────────────────────────────┤
                                                        ▼
                          ec2:RunInstances from a launch template (fresh VM per scan)
             ┌────────── scan VM: EC2 instance (Ubuntu 24.04, docker compose) ────┐
             │ feed containers → redis · pg-gvm · gvmd · openvasd · ospd-openvas  │
             │ runner: wait for feeds → scan → export → upload to S3              │
             │ runner exits → the instance terminates itself                     │
             └────────────────────────────────────────────────────────────────────┘
                                                        ▼
                s3://…-reports-…/reports/YYYY/MM/<run_id>/{report.xml,csv,txt,summary.json}
                                                        │ presigned link (15 min) via MCP
                                                        ▼
                                  ~/Desktop/OpenVAS-Reports/<run_id>/  (user's machine)
```

## Repository layout

| Path | What |
|---|---|
| `bootstrap/` | One-time setup, applied locally: Terraform state bucket, GitHub OIDC, plan/deploy roles, ECR repos |
| `terraform/` | The stack: scan cluster, task, schedule, S3/KMS, MCP service, ALB, token secret |
| `runner/` | Container that drives a scan through gvmd and uploads reports |
| `mcp_server/` | Remote MCP server (Python, MCP SDK 2.x, Streamable HTTP) with tests |
| `.github/workflows/` | `ci.yml` (PRs) and `deploy.yml` (main → approval → build, push, apply) |
| `scanctl` | Admin CLI: manage MCP users, run/stop scans, tail logs, sync reports to Desktop |
| `.mcp.json` | Project MCP config for Claude Code; the token comes from an env var |

## Why the MCP server is a separate service

The scan host is scaled to zero about 29 days a month, so an MCP server inside it would be unreachable most of the time. The MCP server is a small, always-on Fargate task. It doesn't run OpenVAS. It starts, watches and stops the scan task through the ECS API and serves reports from S3. It has no network path to gvmd, and gvmd still only listens on a Unix socket inside the scan task.

## MCP tools

| Tool | Role | What it does |
|---|---|---|
| `whoami` | any | Who you're authenticated as |
| `list_allowed_ranges` | any | Ranges you may scan, default targets |
| `start_scan` | operator | Start a scan (targets checked against the allowlist; one scan at a time) |
| `scan_status` | any | Active and recent scans, with the runner's latest log lines |
| `stop_scan` | operator | Stop a scan; the runner uploads a partial report |
| `list_reports` | any | Completed runs |
| `get_report_summary` | any | Counts by threat level and the top 25 findings |
| `query_findings` | any | Filter findings by CVSS, host, name or CVE |
| `download_report` | any | Short-lived links + a ready command that saves files to `~/Desktop/OpenVAS-Reports/<run_id>/` (PowerShell variant for Windows) |

**Authentication:** each user gets a random bearer token. Only its SHA-256 hash is stored, in Secrets Manager. Tokens map to a role (`viewer` or `operator`), every call is audit-logged with the user name to CloudWatch (`/ecs/openvas`, stream prefix `mcp/`), and revocation takes effect within about a minute. Users need **no AWS credentials**.

**Guardrails:** the server refuses targets outside `allowed_target_cidrs`, as well as hostnames and dash ranges (they can't be checked in advance). It also caps the number of addresses per scan and allows only one concurrent scan. The ALB accepts only the `mcp_allowed_cidrs` sources, uses TLS 1.2/1.3 only and drops invalid headers.

> **Data handling:** when users ask Claude to summarise findings, report contents pass through Claude. Make sure that fits your organisation's policy for vulnerability data. `download_report` keeps raw files out of the conversation: only the links pass through, and the files go straight from S3 to disk.

## First-time setup

### 1. Bootstrap (once, locally, as an admin)
```bash
cd bootstrap
terraform init
terraform apply -var aws_region=us-east-1 -var github_repo=YOUR_ORG/openvas-ecs
terraform output github_variables
```
Set `create_oidc_provider=false` if the account already has the GitHub OIDC provider.

### 2. GitHub settings
- **Repository variables** (Settings → Secrets and variables → Actions → Variables): `AWS_REGION`, `TF_STATE_BUCKET`, `AWS_PLAN_ROLE_ARN` and `AWS_DEPLOY_ROLE_ARN` from the output above. Also `TFVARS`, holding the full contents of your tfvars (see `terraform/terraform.tfvars.example`). Keeping it in a variable keeps VPC IDs and CIDRs out of git. Add `NAME_PREFIX` only if you changed it from `openvas`.
- **Environment** `production` (Settings → Environments) with **required reviewers**. The deploy role only trusts jobs in this environment, so this is your approval gate.
- **Branch protection** on `main`: require PRs and the `ci` checks.

### 3. Prerequisites in AWS
- An **ACM certificate** for `mcp_domain_name` in the same region. Either set `route53_zone_id` or point DNS at the `mcp_alb_dns_name` output yourself.
- Private subnets with **NAT** (image pulls, AWS APIs), with routes to every target VPC (peering or TGW).
- Target security groups must allow inbound from the `scanner_security_group_id` output (or the scanner subnet CIDRs across a TGW).

### 4. Deploy
Merge to `main`. The pipeline runs CI, waits for approval, builds and pushes both images tagged with the commit SHA, runs `terraform apply`, waits for the MCP service to become healthy and checks `/healthz`.

### 5. Add users (admin, needs AWS creds)
```bash
cd terraform && terraform init -backend-config="bucket=<TF_STATE_BUCKET>" -backend-config="region=<region>" && cd ..
./scanctl mcp-user add alice operator
./scanctl mcp-user add bob            # viewer by default
./scanctl mcp-user list
./scanctl mcp-user remove bob
```
`add` prints the token once, with the exact Claude Code command for that user.

## Connecting Claude Code (each user)

Either use the CLI (stored in your `~/.claude.json`):
```bash
claude mcp add --transport http --scope user openvas https://openvas-mcp.example.com/mcp \
  --header "Authorization: Bearer ovm_…"
```
Or, inside a clone of this repo, use the committed `.mcp.json` and keep the token in your environment:
```bash
export OPENVAS_MCP_URL=https://openvas-mcp.example.com
export OPENVAS_MCP_TOKEN=ovm_…
claude      # approve the project MCP server when prompted
```
Then ask things like *"Start a scan of 10.10.5.0/24"*, *"How's the scan going?"*, *"Summarise last month's high-severity findings"* or *"Download the latest report to my Desktop."*

## Getting reports onto the Desktop

- **From Claude Code:** `download_report` returns links valid for 15 minutes and a command that Claude runs with its Bash tool, which writes to `~/Desktop/OpenVAS-Reports/<run_id>/`. It works on macOS, Linux and Windows (the Windows command finds the real Desktop even when OneDrive redirects it).
- **Admins:** `./scanctl fetch <run_id>` or `./scanctl sync-desktop` (mirrors every run; put it in cron/launchd for automatic delivery).
- **S3** remains the system of record (KMS-encrypted, versioned, lifecycle-expired).

## Pipeline details

**`ci.yml`** (every PR, and before every deploy):
- Ruff and pytest for the MCP server (auth, roles, target allowlist, report parsing, HTTP end-to-end with a fake AWS backend).
- Docker builds of both images, plus a Trivy scan that **fails on fixable HIGH/CRITICAL**.
- A Trivy IaC scan, **report-only** at first. Triage it, add a `.trivyignore` for the known privileged scanner container, then make it blocking.
- `terraform fmt` / `validate` / `plan`, using the **read-only plan role**. The plan is posted as a PR comment. The plan role is explicitly denied reading scan reports.

**`deploy.yml`** (push to `main`, or manual):
- Reuses CI, then waits for the `production` approval.
- Pushes `runner` and `mcp` images (immutable SHA tags), then runs plan → apply, then a health check.
- The deploy role is PowerUser plus IAM limited to `openvas-*` names, and it can't modify its own role or the plan role.

**Dependabot** keeps actions, pip, Docker base images and Terraform providers current. Consider pinning third-party actions to commit SHAs.

## Operating (admin CLI)
```bash
./scanctl status | logs -f | logs -f ospd-openvas
./scanctl run 10.10.5.0/24           # bypasses the MCP allowlist: admins only
./scanctl gvm '<get_tasks/>'          # raw GMP via ECS Exec
./scanctl stop                        # graceful: partial report uploaded
./scanctl reports 2026/12
```

## Run timeline and exit codes
1. Instance launch + image pulls: ~5 min.
2. Feed loading: 1–3 h. The runner logs `feeds still loading`.
3. Scan: depends on scope, capped by `max_scan_hours`.
4. Export to S3, then the task stops and the host scales to zero.

Runner exit codes: `0` = done, `2` = stopped/partial (report uploaded), `1` = failed.

## Things to verify on first deployment
- The scan task definition mirrors Greenbone's current community compose layout (feed release 24.10, openvasd in Notus mode). If a container stalls, diff against https://greenbone.github.io/docs/latest/22.4/container/ and adjust `terraform/task.tf`.
- The feed data containers should copy their data and **exit 0** (no `KEEP_ALIVE`). If one keeps running, everything that depends on it waits.
- `ospd-openvas` runs privileged because ECS can't set `seccomp=unconfined`.
- The runner's 15-minute `stopTimeout` (graceful partial export) is accepted on the EC2 launch type. Confirm it with a test `stop_scan`.
- Pin `greenbone_image_tag` once a run succeeds.
