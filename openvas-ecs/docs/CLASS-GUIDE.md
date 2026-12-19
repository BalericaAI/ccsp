# OpenVAS-in-the-Cloud — Class Deployment Guide

A hands-on reference for deploying **Greenbone/OpenVAS** as an on-demand vulnerability
scanner in the cloud, driven from **Claude Code** through a remote **MCP server**,
with the whole thing shipped by a **CI/CD pipeline**. Two fully working variants:
**AWS** and **GCP**.

> This guide documents the system *as actually built and deployed*, including the
> real-world problems we hit and how we solved them — that's the most useful part
> for a security/cloud class.

---

## 1. What you're deploying

OpenVAS (Greenbone Community Edition) is a full vulnerability scanner made of ~15
containers (feed loaders, a Postgres DB, Redis, the `gvmd` manager, two scanner
daemons, etc.). We run it **on demand**: a scan host is created, it runs one scan,
uploads a report, and **destroys itself**. Between scans there is no scan host at
all — you only pay for an always-tiny control plane.

```
 Claude Code (students) ──HTTPS + bearer token──►  MCP server  ──launches──►  scan host (ephemeral)
                                                   (always-on,                 │ runs full Greenbone
                                                    cheap)                     │ stack, scans targets,
                                                        ▲                      │ uploads report, then
 Scheduler (monthly) ───────────────────────────────────┘                     ▼ deletes itself
                                                        reports → object storage (S3 / GCS)
                                                        │ short-lived signed links via MCP
                                                        ▼
                                          ~/Desktop/OpenVAS-Reports/<run_id>/
```

The **MCP server** is the key idea: it's a small always-on service that students
connect Claude Code to. It starts/watches/stops scans and serves reports — so the
expensive scan host can be scaled to zero and still be "reachable" on demand.

---

## 2. The two architectures

### AWS (final design: Docker-Compose-on-EC2)

```
 Claude Code ──HTTPS──► ALB (ACM cert) ──► MCP server (Fargate, always on)
                                              │ ec2:RunInstances
 EventBridge Scheduler ───────────────────────┤
                                              ▼
            ┌─ scan VM: fresh EC2 instance, Ubuntu 24.04 ───────────────────┐
            │ user-data: install Docker → ECR login → docker compose up     │
            │ full 15-service Greenbone stack (all feeds) + runner          │
            │ runner: wait for feeds → scan → export → upload to S3         │
            │ runner exits → instance terminates itself                     │
            └────────────────────────────────────────────────────────────────┘
                                              ▼
                        s3://…-reports-…/reports/YYYY/MM/<run_id>/
```

- **Scan host:** a self-deleting EC2 instance running the unmodified Greenbone
  `docker compose` stack. (See §6 for *why not ECS*.)
- **MCP server:** a Fargate service behind an Application Load Balancer with an
  ACM TLS certificate.
- **Trigger:** EventBridge Scheduler (monthly) and the MCP `start_scan` tool both
  call `ec2:RunInstances` from a launch template.
- **Reports:** S3 (KMS-encrypted, versioned, lifecycle-expired).
- **CI auth:** GitHub OIDC → two IAM roles (read-only `plan`, gated `deploy`).

### GCP (Compute Engine + Cloud Run)

```
 Claude Code ──HTTPS──► Cloud Run MCP server (scales to zero)
                             │ compute.instances.insert
 Cloud Scheduler ─────────────┤
                             ▼
            ┌─ scan VM: fresh Compute Engine instance, Ubuntu 24.04 ────────┐
            │ startup script → docker compose up (same 15-service stack)    │
            │ runner → scan → export → upload to GCS → VM self-deletes      │
            └────────────────────────────────────────────────────────────────┘
                             ▼
             gs://<project>-openvas-scans/reports/YYYY/MM/<run_id>/
```

- **Scan host:** a self-deleting Compute Engine VM running the same compose stack.
- **MCP server:** Cloud Run — HTTPS out of the box on a `*.run.app` URL, scales to
  **$0** when idle, no load balancer or certificate needed.
- **CI auth:** GitHub OIDC → **Workload Identity Federation** → two service accounts.

### Same product, different plumbing

| Concern | AWS | GCP |
|---|---|---|
| Scan host | Self-deleting EC2 instance (docker compose) | Self-deleting Compute Engine VM (docker compose) |
| MCP server | Fargate behind an ALB (always on, ~$25–30/mo) | Cloud Run (scales to zero, ~$0 idle) |
| HTTPS for MCP | ALB + ACM cert + a domain | Built-in `*.run.app` cert (no domain needed) |
| Trigger | EventBridge Scheduler → `ec2:RunInstances` | Cloud Scheduler → `compute.instances.insert` |
| Reports | S3 + KMS | GCS (Google-managed encryption) |
| Token store | Secrets Manager | Secret Manager |
| CI identity | GitHub OIDC → IAM roles | GitHub OIDC → Workload Identity Federation → SAs |

---

## 3. The CI/CD pipeline

Both clouds use the same shape of GitHub Actions pipeline:

1. **CI (`*-ci.yml`)** runs on pull requests: Ruff + pytest on the MCP server, a
   Docker build of both images, and a read-only `terraform plan` (using a
   least-privilege **plan** identity) posted as a PR comment.
2. **Deploy (`*-deploy.yml`)** runs on push to `main`:
   - Lint + tests again.
   - An **approval gate**: the deploy job targets a protected GitHub *Environment*
     (`production` / `production-gcp`) with a **required reviewer**. The cloud
     deploy identity *only* trusts tokens from that environment, so approval is
     enforced by the cloud, not just by GitHub.
   - Build + push both images to the registry (ECR / Artifact Registry), immutable
     tags = the git commit SHA.
   - `terraform apply`, then wait for the MCP service to become healthy.

**Keyless CI.** There are no long-lived cloud keys in GitHub. The runner presents a
short-lived GitHub OIDC token; AWS exchanges it for a role session (OIDC provider +
`sts:AssumeRoleWithWebIdentity`), GCP exchanges it via Workload Identity Federation.
The deploy identity is scoped and gated; the plan identity is read-only.

---

## 4. Deploy it yourself (student runbook)

### Prerequisites
- An AWS account (and/or a **dedicated** GCP project — the scanner needs
  project-wide `compute.instanceAdmin`, so isolate it).
- A GitHub repo with Actions enabled and permission to set repo variables +
  create a protected Environment.
- A network the scanner can route to its targets. For a class demo the cloud's
  **default VPC/network** is fine.
- AWS only: a TLS cert for the MCP endpoint. Easiest path if you own a domain in
  **Cloud DNS / Route 53**: request an ACM cert and DNS-validate it (see §6).

### Steps
1. **Bootstrap (once, locally):**
   ```bash
   # AWS
   cd openvas-ecs/bootstrap && terraform init && \
     terraform apply -var aws_region=us-east-1 -var github_repo=OWNER/REPO
   # GCP
   cd openvas-ecs-Multi/openvas-ecs/gcp/bootstrap && terraform init && \
     terraform apply -var project_id=MY_PROJECT -var github_repo=OWNER/REPO
   ```
   Bootstrap creates the Terraform state bucket, the image registry, the CI
   identities (OIDC/WIF + roles/SAs), and prints the values for the next step.
2. **GitHub settings:** set the repo **Variables** from the bootstrap output
   (region, state bucket, role/SA ARNs, and a `TFVARS` / `GCP_TFVARS` variable
   holding your full tfvars). Create the protected **Environment**
   (`production` / `production-gcp`) with yourself as a **required reviewer**.
3. **Deploy:** push to `main`. Approve the run when it pauses at the gate. The
   pipeline builds the images and applies Terraform.
4. **Add a user (needs cloud creds):**
   ```bash
   ./scanctl mcp-user add alice operator   # prints the token + the exact
   ./scanctl mcp-user add bob              # Claude Code command for that user
   ```
5. **Connect Claude Code:**
   ```bash
   claude mcp add --transport http --scope user openvas https://<mcp-endpoint>/mcp \
     --header "Authorization: Bearer ovm_…"
   ```
   Then ask: *"Start a scan of 10.10.5.0/24"*, *"How's the scan going?"*,
   *"Summarise last month's high-severity findings"*, *"Download the latest report
   to my Desktop."*

---

## 5. MCP tools (what students can do from Claude Code)

| Tool | Role | Does |
|---|---|---|
| `whoami` | any | Who you're authenticated as |
| `list_allowed_ranges` | any | What you may scan + default targets |
| `start_scan` | operator | Launch a scan (targets checked against an allowlist; one at a time) |
| `scan_status` | any | Active/recent scans + live runner log |
| `stop_scan` | operator | Stop a scan (uploads a partial report) |
| `list_reports` / `get_report_summary` / `query_findings` | any | Browse results |
| `download_report` | any | Short-lived signed links + a ready command that saves files to the Desktop |

**Auth model:** each user gets a random bearer token; only its SHA-256 hash is
stored (in Secrets Manager / Secret Manager). Tokens map to a role (`viewer` /
`operator`), every call is audit-logged, and revocation takes effect in ~a minute.
Students need **no cloud credentials** — just the token.

---

## 6. Lessons from the build (the interesting part)

These are real problems we hit deploying this. They're the teachable moments.

### A. ECS caps a task at 10 containers — Greenbone has 15
The first AWS design ran the scan as a single **ECS task**. It failed on
`RegisterTaskDefinition: Too many containers`. **"Containers per task definition"
is a hard AWS quota of 10** (`L-5046A93A`, *non-adjustable* — not raisable by any
account tier or support request). Greenbone's compose has 15 tightly-coupled
services that must share task-local volumes and `127.0.0.1`, so they can't be split
across tasks. We first trimmed to 10 by dropping feed containers — but that dropped
**`data-objects`**, the feed that provides scan *configs* (like "Full and fast"), so
the scanner could never find a config and hung forever.
**Fix:** stop fighting the orchestrator. We re-architected the scan host to plain
**Docker Compose on an EC2 instance** — no 10-container cap, and OpenVAS runs exactly
as upstream ships it (even the `cap_add`/`seccomp=unconfined` the scanner wants, with
no privileged mode). This is a classic **impedance mismatch**: lifting a Compose app
onto a managed container orchestrator hits the orchestrator's opinions. The GCP
variant never had this problem because it was VM-based from the start.

### B. TLS for the AWS MCP endpoint
The MCP ALB needs a real certificate. We didn't need to buy a domain — a domain
already in **Cloud DNS** (`balerica-ai.org`) worked: request an **ACM** cert for a
subdomain, drop the one DNS-validation `CNAME` into the Cloud DNS zone, and it's
`ISSUED` in minutes. Then a second `CNAME` points the subdomain at the ALB.
**Lesson:** ACM DNS validation is cross-provider — your DNS can live anywhere.
(GCP side-stepped this entirely: Cloud Run serves trusted HTTPS on `*.run.app`.)

### C. Untested code bites in the runtime, not the build
The runner image *built* fine but crashed on first run: `cmd()` called
`gmp.send_command()` (which returns a raw XML **string**) and then `.findtext()` on
it. The connection's parse transform only applies to the high-level `gmp.*` methods,
not `send_command()`. The fix needed two iterations (parse the string → *encode it
to bytes first*, because the transform does `etree.XML(bytes(response))`).
**Lesson:** a green `docker build` only proves dependencies install — it says nothing
about whether the program runs. Validate behavior, not just the build.

### D. IAM: least privilege means you *will* miss one
The EC2 scan host could log in to ECR and launch containers but failed to read its
config from S3: the objects are **SSE-KMS** encrypted, and the instance role had
`kms:GenerateDataKey`/`Encrypt` (for writing) but not **`kms:Decrypt`** (for reading).
**Lesson:** KMS-encrypted S3 reads need `kms:Decrypt` *and* `s3:GetObject` — the error
even points at the key, not the bucket.

### E. Terraform resource-ordering on teardown
Removing the ECS capacity provider failed: *"cannot be deleted because it is
associated with cluster."* Terraform deleted the provider before disassociating it.
**Lesson:** some resources need an explicit disassociation step before delete;
when a transition is ambiguous, do the disassociation out-of-band and re-apply.

### F. Cost shape
- **AWS:** always-on cost is the ALB + tiny Fargate MCP task (~$25–30/mo). Scan
  hosts are ephemeral (a few $ per run). No NAT if you run in public subnets with
  a public IP + an S3 gateway endpoint.
- **GCP:** Cloud Run is ~$0 idle; the only standing cost is Cloud NAT (~$1/day) if
  you create one. Scan VMs are ephemeral; Spot cuts them 60–90% (preemption loses
  the run).

---

## 7. Repo layout

| Path | What |
|---|---|
| `openvas-ecs/` | AWS variant (Docker-on-EC2 scan host + Fargate MCP). `terraform/`, `bootstrap/`, `runner/`, `mcp_server/`, `scanctl`. |
| `openvas-ecs/terraform/files/` | The rendered `compose.yaml` (full 15-service stack) and the EC2 `scan-userdata.sh`. |
| `openvas-ecs-Multi/` | Multi-cloud variant: shared `mcp_server/` (with `backends/aws.py` + `backends/gcp.py`) and `runner/`, plus `aws/` and `gcp/` Terraform. |
| `openvas-ecs-Multi/openvas-ecs/gcp/` | GCP variant (Compute Engine + Cloud Run). |
| `.github/workflows/` | `openvas-ci.yml` / `openvas-deploy.yml` (AWS) and `openvas-gcp-ci.yml` / `openvas-gcp-deploy.yml` (GCP). |
| `openvas-ecs/docs/` | This guide and the Entra ID integration guide. |

---

## 8. Safety notes for students

- The scanner is a **dual-use** tool. Only scan systems you are **authorized** to
  scan — in this class, the lab hosts in your own account. The MCP server enforces
  an allowlist (`allowed_target_cidrs`); don't widen it to the internet.
- Reports contain vulnerability detail about real hosts. Treat them as confidential;
  `download_report` keeps raw files out of the chat and writes them straight to disk.
- Keep the MCP endpoint locked down: a source-IP allowlist (Cloud Armor / ALB SG)
  and/or identity-governed access (see the **Entra ID** guide) on top of the bearer
  tokens.
