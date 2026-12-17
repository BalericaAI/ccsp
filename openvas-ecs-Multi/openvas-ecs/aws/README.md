# OpenVAS on AWS (ECS)

Greenbone Community Edition (OpenVAS) runs as an on-demand ECS task with no GUI. It is controlled through a **remote MCP server** that any authorised Claude Code user can connect to. Reports land in **S3**, and Claude Code saves them to the user's **Desktop**. Everything is deployed by a **GitHub Actions** pipeline.

```
 Claude Code users ──HTTPS + bearer token──► ALB ──► MCP server (Fargate, always on, roughly $25-30/mo incl. ALB)
                                                        │ ecs:RunTask / StopTask, S3 read, log tail
 EventBridge (monthly) ─────────────────────────────────┤
                                                        ▼
                          capacity provider: ASG 0 → 1 (EC2, only while scanning)
             ┌────────── scan task (awsvpc ENI in your private subnet) ───────────┐
             │ feed containers → redis · pg-gvm · gvmd · openvasd · ospd-openvas  │
             │ runner: wait for feeds → scan → export                             │
             └────────────────────────────────────────────────────────────────────┘
                                                        ▼
                s3://…-reports-…/reports/YYYY/MM/<run_id>/{report.xml,csv,txt,summary.json}
                                                        │ presigned link (15 min) via MCP
                                                        ▼
                                  ~/Desktop/OpenVAS-Reports/<run_id>/  (user's machine)
```

See the [root README](../README.md) for the repo layout, MCP tools, user setup in Claude Code and the shared pipeline. This page covers the AWS deployment only.

## Why the MCP server is a separate service

The scan host is scaled to zero about 29 days a month, so an MCP server inside it would be unreachable most of the time. The MCP server is a small, always-on Fargate task. It doesn't run OpenVAS. It starts, watches and stops the scan task through the ECS API and serves reports from S3. It has no network path to gvmd, and gvmd still only listens on a Unix socket inside the scan task.

## Security notes (AWS)
- **ALB:** only accepts `mcp_allowed_cidrs`, uses TLS 1.2/1.3 only and drops invalid headers. The MCP task accepts traffic only from the ALB security group.
- **MCP server permissions:** it can run, describe and stop the scan task (scoped to the cluster), read reports, read token hashes and pass only the two scan roles.
- **CI plan role:** explicitly denied reading report objects.

## First-time setup

### 1. Bootstrap (once, locally, as an admin)
```bash
cd aws/bootstrap
terraform init
terraform apply -var aws_region=us-east-1 -var github_repo=YOUR_ORG/openvas-ecs
terraform output github_variables
```
Set `create_oidc_provider=false` if the account already has the GitHub OIDC provider.

### 2. GitHub settings
- **Repository variables** (Settings → Secrets and variables → Actions → Variables): `AWS_REGION`, `TF_STATE_BUCKET`, `AWS_PLAN_ROLE_ARN` and `AWS_DEPLOY_ROLE_ARN` from the output above. Also `TFVARS`, holding the full contents of your tfvars (see `aws/terraform/terraform.tfvars.example`). Keeping it in a variable keeps VPC IDs and CIDRs out of git. Add `NAME_PREFIX` only if you changed it from `openvas`.
- **Environment** `production` (Settings → Environments) with **required reviewers**. The deploy role only trusts jobs in this environment, so this is your approval gate.
- **Branch protection** on `main`: require PRs and the `ci` checks.

### 3. Prerequisites in AWS
- An **ACM certificate** for `mcp_domain_name` in the same region. Either set `route53_zone_id` or point DNS at the `mcp_alb_dns_name` output yourself.
- Private subnets with **NAT** (image pulls, AWS APIs), with routes to every target VPC (peering or TGW).
- Target security groups must allow inbound from the `scanner_security_group_id` output (or the scanner subnet CIDRs across a TGW).

### 4. Deploy
Merge to `main`. `deploy-aws.yml` runs CI, waits for approval, builds and pushes both images tagged with the commit SHA, runs `terraform apply`, waits for the MCP service to become healthy and checks `/healthz`.

### 5. Add users (admin, needs AWS creds)
```bash
terraform -chdir=aws/terraform init -backend-config="bucket=<TF_STATE_BUCKET>" -backend-config="region=<region>"
aws/scanctl mcp-user add alice operator
aws/scanctl mcp-user add bob            # viewer by default
aws/scanctl mcp-user list
aws/scanctl mcp-user remove bob
```
`add` prints the token once, with the exact Claude Code command for that user.

## Connecting Claude Code
See the root README. On AWS the server is named `openvas-aws`, and the env vars are `OPENVAS_MCP_URL` and `OPENVAS_MCP_TOKEN`.

## Getting reports onto the Desktop

- **From Claude Code:** `download_report` returns links valid for 15 minutes and a command that Claude runs with its Bash tool, which writes to `~/Desktop/OpenVAS-Reports/<run_id>/`. It works on macOS, Linux and Windows (the Windows command finds the real Desktop even when OneDrive redirects it).
- **Admins:** `aws/scanctl fetch <run_id>` or `aws/scanctl sync-desktop` (mirrors every run; put it in cron/launchd for automatic delivery).
- **S3** remains the system of record (KMS-encrypted, versioned, lifecycle-expired).

## Pipeline (AWS specifics)
- **`deploy-aws.yml`:** runs on pushes to `main` that touch `aws/terraform`, `runner` or `mcp_server`. It reuses CI, waits for the `production` environment approval, pushes images with immutable SHA tags to ECR, then runs plan → apply and a health check.
- **Deploy role:** PowerUser plus IAM limited to `openvas-*` names, and it can't modify its own role or the plan role.
- **GitHub variables:** `AWS_REGION`, `TF_STATE_BUCKET`, `AWS_PLAN_ROLE_ARN`, `AWS_DEPLOY_ROLE_ARN` and `TFVARS`. Add `NAME_PREFIX` only if you changed it.

## Operating (admin CLI)
```bash
aws/scanctl status | logs -f | logs -f ospd-openvas
aws/scanctl run 10.10.5.0/24           # bypasses the MCP allowlist: admins only
aws/scanctl gvm '<get_tasks/>'          # raw GMP via ECS Exec
aws/scanctl stop                        # graceful: partial report uploaded
aws/scanctl reports 2026/12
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
