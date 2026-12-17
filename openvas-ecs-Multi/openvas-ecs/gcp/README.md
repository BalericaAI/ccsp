# OpenVAS on GCP (Compute Engine + Cloud Run)

This is the same product as the AWS deployment: the same runner, the same MCP server and tools, the same report layout and the same Claude Code experience. Only the infrastructure differs. See the [root README](../README.md) for the MCP tools, connecting Claude Code and the shared pipeline.

```
 Claude Code users ──HTTPS + bearer token──► [optional: HTTPS LB + Cloud Armor allowlist]
                                                      │
                                                      ▼
                                   MCP server (Cloud Run, scales to zero)
                                      │ writes requests/<scan>.env, creates VM from template
 Cloud Scheduler (monthly) ───────────┤ (calls the Compute API directly)
                                      ▼
        ┌──────── scan VM (Ubuntu 24.04, internal IP only, one per scan) ────────┐
        │ startup script: install Docker → pull Greenbone + runner → compose up  │
        │ feed containers → redis · pg-gvm · gvmd · openvasd · ospd-openvas      │
        │ runner: feeds → scan → export → heartbeat to status/<scan>.json        │
        │ runner exits → VM deletes itself (hard cap: max_run_duration)          │
        └────────────────────────────────────────────────────────────────────────┘
                                      ▼
   gs://<project>-openvas-scans/reports/YYYY/MM/<run_id>/{report.xml,csv,txt,summary.json}
                                      │ V4 signed link (15 min) via MCP
                                      ▼
                       ~/Desktop/OpenVAS-Reports/<run_id>/  (user's machine)
```

## How it maps from AWS

| Concern | AWS | GCP |
|---|---|---|
| Scan host | ECS task on an EC2 ASG that scales 0→1 | A fresh Compute Engine VM per scan that deletes itself |
| Container orchestration | ECS task definition | Docker Compose on the VM (Greenbone's own model) |
| Scanner privileges | `privileged` (ECS can't set seccomp=unconfined) | **Exactly what upstream asks for:** NET_ADMIN/NET_RAW + unconfined seccomp/apparmor, no privileged mode |
| Runaway protection | `max_scan_hours` in the runner | Same, **plus** the VM's `max_run_duration` (it is deleted regardless) |
| MCP server | Fargate service behind an ALB (always on) | Cloud Run (scales to zero); optional global LB + Cloud Armor |
| Monthly trigger | EventBridge Scheduler → ECS RunTask | Cloud Scheduler → Compute `instances.insert` |
| Progress | CloudWatch Logs | Runner heartbeat in `status/<scan_id>.json` (+ Cloud Logging) |
| Graceful stop | ECS StopTask → SIGTERM | Stop flag `requests/<scan_id>.stop`, checked every minute |
| Reports | S3 + KMS | GCS (Google-managed encryption) |
| Token store | Secrets Manager | Secret Manager |
| CI auth | GitHub OIDC → IAM roles | GitHub OIDC → Workload Identity Federation → service accounts |

`scan_id` on GCP is the VM name, e.g. `openvas-scan-20261217-153000`. The monthly run is always `openvas-scan-scheduled`, and that fixed name stops two scheduled runs from overlapping.

## Cost (rough)
- **Scan VM:** e2-standard-4 plus a 100 GB pd-balanced disk, only while scanning (a few dollars per run; `use_spot = true` cuts it by roughly 60–90%, but a preemption loses the run).
- **Cloud Run:** ≈ $0 idle.
- **Optional load balancer + Cloud Armor:** ≈ $20–25/month.
- **Cloud NAT:** ≈ $1/day if you let Terraform create it, plus traffic.

## First-time setup

### 0. Use a dedicated project
The MCP server and scheduler need `roles/compute.instanceAdmin.v1` to create VMs, and that role applies project-wide. Isolating the scanner in its own project keeps that grant harmless. If the network is a Shared VPC, also grant the scan, MCP and scheduler service accounts `roles/compute.networkUser` on the scanner subnet in the host project.

### 1. Bootstrap (once, locally, as project owner)
```bash
cd gcp/bootstrap
terraform init
terraform apply -var project_id=my-openvas-project -var github_repo=YOUR_ORG/openvas-ecs
terraform output github_variables
```

### 2. GitHub settings
- **Repository variables:** `GCP_PROJECT_ID`, `GCP_REGION`, `GCP_WIF_PROVIDER`, `GCP_PLAN_SA`, `GCP_DEPLOY_SA` and `GCP_TF_STATE_BUCKET` (from the output above). Also `GCP_TFVARS`, holding the full contents of your tfvars (see `gcp/terraform/terraform.tfvars.example`).
- **Environment** `production-gcp` with **required reviewers**. The deploy service account only trusts tokens from this environment.

### 3. Network prerequisites
- **Routing:** the scanner subnet must reach every target VPC (VPC peering, NCC, or HA VPN between VPCs).
- **Outbound internet:** either `create_nat = true` or existing Cloud NAT. It is needed for Ubuntu packages, the Greenbone registry and Artifact Registry.
- **Target firewall rules:** allow inbound from the `scanner_service_account` output (same VPC), or from `scanner_subnet_cidr` (peered VPCs).

### 4. Deploy
Merge to `main`. `deploy-gcp.yml` runs CI, waits for approval, pushes both images to Artifact Registry (immutable SHA tags) and runs `terraform apply`.

If you set `mcp_domain_name`, point its A record at the `mcp_lb_ip` output, or set `dns_managed_zone`. The managed certificate becomes ACTIVE 15–60 minutes after DNS resolves.

### 5. Add users (admin, needs gcloud creds)
```bash
terraform -chdir=gcp/terraform init -backend-config="bucket=<GCP_TF_STATE_BUCKET>"
gcp/scanctl mcp-user add alice operator
gcp/scanctl mcp-user add bob          # viewer
gcp/scanctl mcp-user list
gcp/scanctl mcp-user remove bob
```
Each change adds a new Secret Manager version and disables the older ones, so revoked hashes can't come back.

## Operating (admin CLI)
```bash
gcp/scanctl run 10.10.5.0/24        # admin-only: bypasses the MCP allowlist
gcp/scanctl status                  # scan VMs
gcp/scanctl status openvas-scan-…   # heartbeat: phase, progress, last log lines
gcp/scanctl serial openvas-scan-…   # boot/startup-script output (Docker install, pulls, self-delete)
gcp/scanctl logs openvas-scan-… ospd-openvas
gcp/scanctl stop openvas-scan-…     # graceful (partial report); add --force to delete the VM
gcp/scanctl fetch 20261217T153000Z  # to ~/Desktop/OpenVAS-Reports/
gcp/scanctl sync-desktop
```
For debugging, set `enable_iap_ssh = true` and `keep_vm_on_failure = true`, then run `gcp/scanctl ssh <scan_id>`. The containers are under `/opt/openvas` (`docker compose ps`, `docker compose logs`).

## Security notes (GCP)
- **Scan VM:** no external IP, no inbound firewall rules, Shielded VM, OS Login, and project SSH keys blocked. Its service account can write logs, use the scans bucket, pull images, and delete only VMs named `openvas-scan-*` in its zone (IAM condition).
- **MCP server:** creates VMs only from the Terraform template, refuses targets outside `allowed_target_cidrs`, and signs report URLs as itself (`serviceAccountTokenCreator` on its own SA only).
- **Ingress:** without `mcp_domain_name`, Cloud Run is reachable from the internet and protected by the bearer tokens alone. Use the load balancer + Cloud Armor option if you want a source-IP allowlist like the AWS ALB.
- **Plan SA:** `viewer` + `securityReviewer`; it can't read secrets or report objects.
- **Deploy SA:** broad (editor + IAM admin) within the dedicated project, and only usable from the approved `production-gcp` environment.
- **Bucket:** uniform access, public access prevention enforced, versioned, lifecycle-expired. Add CMEK if your policy requires it.

## Things to verify on first deployment
- `docker-compose-v2` installs from Ubuntu 24.04's archive, and the `gcplogs` Docker log driver works on the image. `gcp/scanctl serial` shows both.
- The scan VM's container logs appear in Cloud Logging under `gcplogs-docker-driver` (used by `scanctl logs`). The MCP status doesn't depend on it, because it reads the GCS heartbeat.
- The `compute.instances.delete` IAM condition (name prefix) lets the VM delete itself. If not, the VM still dies at `max_run_duration`, but fix the condition.
- The Greenbone compose layout is unchanged upstream. Diff against https://greenbone.github.io/docs/latest/22.4/container/ if a container stalls.
- Graceful stop: run `stop_scan` on a test scan and check that a partial report lands in `reports/`.
