# Highly Available Three-Tier Infrastructure on AWS (Terraform)

A three-tier AWS environment built with Terraform: a public load balancer, application servers in private subnets that scale automatically across two Availability Zones, and a private PostgreSQL database. Deployments run through GitHub Actions with a manual approval step, and the pipeline authenticates to AWS with OIDC instead of stored access keys.

I built it to learn how AWS networking, IAM, Auto Scaling, and CI/CD fit together, and to practise diagnosing failures. The application is a simple Nginx page on purpose. The focus is the infrastructure around it.

---

## Architecture

```mermaid
flowchart TB
    Internet([Internet]) --> IGW[Internet gateway]
    IGW --> ALB[Application Load Balancer<br/>public subnets, 2 AZs]
    ALB --> EC2A[EC2 instance<br/>private app subnet, AZ a]
    ALB --> EC2B[EC2 instance<br/>private app subnet, AZ b]
    EC2A --> RDS[(RDS PostgreSQL<br/>private DB subnets)]
    EC2B --> RDS
    EC2A -. outbound only .-> NAT[NAT gateways<br/>one per AZ]
    EC2B -. outbound only .-> NAT
    NAT --> IGW
```

| Tier | Component | Subnets |
|---|---|---|
| Web | Application Load Balancer (HTTP) | Public, 2 AZs |
| Application | EC2 instances in an Auto Scaling group | Private app, 2 AZs |
| Data | RDS PostgreSQL, Multi-AZ | Private DB, 2 AZs |

Region: `ap-south-1`.

## AWS services used

VPC, subnets and route tables, Internet Gateway, NAT Gateway, Application Load Balancer, EC2, Auto Scaling, RDS PostgreSQL, IAM, Secrets Manager, CloudWatch, CloudTrail, S3, Systems Manager (Session Manager), GitHub Actions with OIDC.

---

## Network design

| Subnet tier | CIDRs | Purpose |
|---|---|---|
| VPC | `10.0.0.0/16` | |
| Public | `10.0.1.0/24`, `10.0.2.0/24` | Load balancer and NAT gateways |
| Private app | `10.0.11.0/24`, `10.0.12.0/24` | Application servers, no public IPs |
| Private DB | `10.0.21.0/24`, `10.0.22.0/24` | Database, no route to the internet |

- Public subnets route `0.0.0.0/0` to the internet gateway.
- Private app subnets route `0.0.0.0/0` to a NAT gateway in their AZ, so servers can download packages but nothing on the internet can start a connection to them.
- The DB subnets have no internet route.

## Traffic flow

```text
Internet -> ALB (80) -> EC2 instances (80) -> RDS PostgreSQL (5432)
```

Neither the EC2 instances nor the database are reachable from the internet.

## Security groups

One group per tier, chained by reference instead of IP range, so the rules keep working when instances are replaced or scaled.

| Group | Inbound |
|---|---|
| ALB | HTTP 80 and HTTPS 443 from `0.0.0.0/0` |
| Application | HTTP 80 from the ALB group only |
| Database | PostgreSQL 5432 from the application group only |

Port 22 is not open in any group. Servers are administered through SSM Session Manager.

---

## Compute: EC2 and Auto Scaling

- Launch template: `t3.micro`, Amazon Linux, Nginx installed through user data, IMDSv2 required (`http_tokens = required`), instance tags.
- Auto Scaling group: min 2, desired 2, max 4, spread across the two private app subnets.
- Target tracking on average CPU at 50%.
- **Health check type: `ELB`** with a 300-second grace period, so the group replaces instances that fail the load balancer's health check. With the default `EC2` type, an application that has crashed on a running machine would never be replaced.
- Root volume is encrypted (`encrypted = true` in the launch template).

## Load balancer

- The ALB listens on HTTP 80 and forwards to a target group.
- The health check path is a dedicated `/health` endpoint (Nginx serves a static file) that expects HTTP 200.

## Database: RDS PostgreSQL

| Setting | Value |
|---|---|
| Engine | PostgreSQL 16, `db.t3.micro`, 20 GB gp3 |
| Placement | Private DB subnet group across 2 AZs, not publicly accessible |
| Multi-AZ | Enabled in the deployed environment, configurable through the `multi_az` variable |
| Encryption | Storage encrypted |
| Password | Managed by RDS and stored in Secrets Manager (`manage_master_user_password`), so it never appears in code or Terraform state |
| Backups | 1-day retention, no final snapshot (dev settings) |

## IAM

- EC2 instances use an IAM role and instance profile with the CloudWatch agent and SSM managed policies. There are no access keys on any server.
- The instance role has no RDS permissions. Calling the RDS API from inside an instance is refused, which is intended least privilege.

---

## Audit logging

A multi-region CloudTrail trail records API activity, with log file validation enabled. Logs are delivered to a private S3 bucket that has:

- All public access blocked
- Versioning and server-side encryption (SSE-S3)
- A lifecycle rule that deletes logs after 30 days
- A bucket policy that lets only CloudTrail write, and denies requests that do not use HTTPS

Delivery of log files to the bucket was confirmed after deployment.

## Monitoring

A CloudWatch alarm fires when average CPU stays above 70% for two 5-minute periods. It does not send notifications yet (see Planned).

---

## Terraform structure

```text
terraform/
├── environments/
│   ├── dev/        backend.tf, main.tf, variables.tf, outputs.tf, ...
│   └── prod/       structure only, not deployed
└── modules/
    ├── vpc/
    ├── security_groups/
    ├── alb/
    ├── ec2/
    ├── autoscaling/
    ├── rds/
    ├── iam/
    ├── cloudwatch/
    └── audit/      S3 log bucket and CloudTrail
```

State is stored in S3 with versioning, server-side encryption, blocked public access, and state locking.

## CI/CD with GitHub Actions and OIDC

```text
Push to main
   -> format check, init, validate, plan   (CI role, read-only)
   -> manual approval on the "dev" environment
   -> terraform apply                       (deploy role)
```

- GitHub authenticates to AWS with OIDC, which gives temporary credentials per run. No long-lived access keys are stored anywhere.
- Two roles with different trust policies:
  - **CI role:** read-only permissions plus state access. Its trust policy only accepts jobs on the `main` branch of this repository.
  - **Deploy role:** scoped permissions to create this project's resources. Its trust policy only accepts jobs that use the `dev` GitHub environment, which requires manual approval.
- A concurrency group stops two runs from changing the same state at once.
- The OIDC provider and the two roles were created manually in the console as a one-time bootstrap step, not in Terraform.

---

## Verified results

Each of these was run on a deployed environment that was destroyed afterwards. The screenshots come from more than one deployment of the same stack, so resource IDs differ between images. Numbers in the Evidence column refer to the screenshots below.

| Test | What happened | Evidence |
|---|---|---|
| Deployment through the pipeline | The plan job ran on push, the apply job waited for approval on the `dev` environment, then succeeded after a series of IAM permission errors were fixed (see Troubleshooting) | 18, 19 |
| Application reachable through the load balancer | The Nginx page loaded over the load balancer's DNS name | 01, 02 |
| Healthy targets | Two targets healthy, one in each AZ | 03 |
| Instance termination | After an instance was terminated, the Auto Scaling group launched a replacement (activity cause: EC2 health check, instance terminated) | 05, 06, 07 |
| Application-level failure | Changed the health check path to one that does not exist. Both targets went unhealthy, the Auto Scaling group terminated them with the cause "ELB system health check failure" and launched replacements, and after the path was restored the targets returned to healthy | 04, 07, 08 |
| RDS Multi-AZ failover | Forced a failover. The events show the failover started and completed within the same minute, and a standby exists in a second AZ | 09, 10 |
| Session Manager | Connected to a private instance with no SSH key and no open port 22. Nginx was active and `/health` returned HTTP 200 from the instance | 13 |
| Network path to the database | A TCP connection from the application instance to the RDS endpoint on port 5432 succeeded (connectivity test only) | 14 |
| Audit logging | CloudTrail trail logging with log file validation enabled, and log files delivered to the private S3 bucket | 20, 21 |
| Security group chain | ALB group allows 80 and 443 from the internet, the app group allows 80 from the ALB group, and the DB group allows 5432 from the app group | 15, 16, 17 |
| Managed database password | RDS shows a Secrets Manager credentials ARN, and the secret exists | 11, 12 |

### Screenshots

**Application and load balancer**

![01 Application page through the load balancer](docs/screenshots/01-alb-page.png)

![02 Load balancer: active, internet-facing, 2 AZs](docs/screenshots/02-alb-overview.png)

**Targets and Auto Scaling**

![03 Target group: two healthy targets, one per AZ](docs/screenshots/03-target-group-healthy.png)

![04 Target group: both targets unhealthy after the health check path was changed](docs/screenshots/04-target-group-unhealthy.png)

![05 Auto Scaling group: desired 2, scaling limits 2 to 4](docs/screenshots/05-asg-overview.png)

![06 Auto Scaling group: replacement in service, failed instance terminating](docs/screenshots/06-asg-replacement.png)

![07 Auto Scaling activity history: terminations and replacements](docs/screenshots/07-asg-activity-history.png)

![08 Target group after recovery: two healthy targets](docs/screenshots/08-target-group-after-recovery.png)

**Database**

![09 RDS events: Multi-AZ failover started and completed](docs/screenshots/09-rds-failover-events.png)

![10 RDS: primary and secondary availability zones](docs/screenshots/10-rds-multi-az-cli.png)

![11 RDS: managed master credentials in Secrets Manager](docs/screenshots/11-rds-connectivity.png)

![12 Secrets Manager: RDS-managed secret](docs/screenshots/12-secrets-manager.png)

**Access and connectivity**

![13 Session Manager: Nginx running and /health returning 200](docs/screenshots/13-ssm-session-nginx-health.png)

![14 Port 5432 reachable from the application instance](docs/screenshots/14-port-5432-reachable.png)

**Security groups**

![15 ALB security group](docs/screenshots/15-sg-alb.png)

![16 Application security group](docs/screenshots/16-sg-app.png)

![17 Database security group](docs/screenshots/17-sg-db.png)

**Pipeline and audit logging**

![18 Pipeline run: checks and apply succeeded](docs/screenshots/18-pipeline-run.png)

![19 Deployment approved on the dev environment](docs/screenshots/19-deployment-approved.png)

![20 S3 audit log bucket with CloudTrail log files](docs/screenshots/20-s3-audit-logs.png)

![21 CloudTrail trail: logging, multi-region, log file validation enabled](docs/screenshots/21-cloudtrail-trail.png)

---

## Cost

| Resource | Why it costs |
|---|---|
| NAT gateways (2) | Hourly charge each plus data processed |
| RDS (Multi-AZ) | Hourly instance charge, roughly double single-AZ |
| ALB | Hourly charge |
| EC2 (2 to 4 `t3.micro`) | Hourly per instance |
| Public IPv4 addresses | Hourly charge per address |

How it is kept down:

- The environment is destroyed after every session (`terraform destroy`), and the console is checked afterwards for leftover NAT gateways, Elastic IPs, load balancers, and RDS instances.
- Smallest practical instance sizes, and Auto Scaling bounds of 2 to 4.
- CloudTrail logs expire after 30 days.
- Dev backup retention is short, and no final snapshot is taken.

Check the AWS Pricing Calculator for current numbers.

## Design decisions: dev vs production

| Decision | This deployment | Production |
|---|---|---|
| NAT gateways | One per AZ | One per AZ |
| RDS Multi-AZ | Enabled and tested, for the demo | Always on |
| Backups and deletion | 1 day, no final snapshot, no deletion protection | Longer retention, final snapshot, deletion protection |
| TLS | HTTP only | HTTPS with ACM |
| Lifetime | Created and destroyed per session | Always on |

---

## Security summary

- Private app and database subnets, no public IPs on servers, database not publicly accessible.
- Security groups chained by reference, with no SSH port open.
- IMDSv2 required, IAM instance role instead of keys, access through Session Manager.
- Encrypted RDS storage and a managed master password in Secrets Manager.
- OIDC for CI/CD, separate CI and deploy roles, approval gate, and exact-match trust policies tied to the repository, branch, and environment.
- Scoped deploy permissions: IAM actions limited to one role, `iam:PassRole` limited to EC2, KMS limited to RDS and Secrets Manager.
- CloudTrail with log file validation, delivering to a private, encrypted bucket.
- No credentials or Terraform state in the repository.

---

## Configuration

### Prerequisites

- AWS account, AWS CLI, Terraform, Git, and a GitHub repository
- Region: `ap-south-1`

### One-time bootstrap (created manually)

1. S3 bucket for Terraform state with versioning, encryption, and blocked public access. Set its name and key in `terraform/environments/dev/backend.tf`.
2. GitHub OIDC identity provider in IAM (`token.actions.githubusercontent.com`, audience `sts.amazonaws.com`).
3. CI role, trusting this repository's `main` branch, with read-only permissions plus state access.
4. Deploy role, trusting this repository's `dev` environment, with the scoped deploy permissions.
5. GitHub environment `dev` with required reviewers enabled.
6. Repository variable `AMI_ID` (an Amazon Linux AMI available in `ap-south-1`).
7. Role ARNs set in the workflow files. They are currently hardcoded there. An account ID is an identifier, not a credential, and moving the ARNs into repository variables is planned.

GitHub now includes the owner and repository IDs in the OIDC `sub` claim. If a role cannot be assumed, compare the token's `sub` with the trust policy first.

### Input variables

| Variable | Purpose | Example |
|---|---|---|
| `ami_id` | AMI for the launch template | `ami-xxxxxxxx` |
| `instance_type` | EC2 size | `t3.micro` |
| `target_cpu_utilization` | Auto Scaling CPU target | `50` |
| `multi_az` (RDS module) | Standby in a second AZ | `true` or `false` |

Copy `terraform.tfvars.example` to `terraform.tfvars` for local runs. The real file is ignored by Git.

### Deploying

Through the pipeline: push to `main`, check the plan, then approve the `dev` deployment. The load balancer address is the `alb_dns_name` output at the end of the apply log.

Locally, run from the environment folder, because `plan` only reads `.tf` files in the current directory:

```bash
cd terraform/environments/dev
terraform init
terraform plan
terraform apply
```

### Tearing down

```bash
cd terraform/environments/dev
terraform destroy
```

Then confirm in the console that no NAT gateways, Elastic IPs, load balancers, RDS instances, or trails remain. The state bucket, OIDC provider, and roles are outside this Terraform and stay.

---

## Troubleshooting

Real issues from building and deploying this, each with symptom, diagnosis, root cause, and fix, are in [`docs/TROUBLESHOOTING.md`](docs/TROUBLESHOOTING.md). The main lesson was how tightly scoped IAM policies behave: every extra API call Terraform makes can surface as a separate `AccessDenied`, and each error names the exact action to add.

---

## Limitations

- The listener is HTTP only. Port 443 is open in the ALB security group, but there is no HTTPS listener or certificate yet.
- The Nginx page does not use the database. Network connectivity to the database was verified, but no application connects to it.
- The CloudWatch alarm has no notification action.
- The load balancer and application security groups allow all outbound traffic. The database group defines no outbound rule.
- The deploy role can attach policies to the EC2 role. A `iam:PolicyARN` condition is planned.
- The OIDC provider and roles were created manually.
- The CloudTrail trail lives in the same stack and is destroyed with it. A real account would keep it in a separate baseline stack.
- The `prod` environment is a folder structure only. It has not been deployed or tested.

## Planned

- Move the application onto a small Python app that reads and writes PostgreSQL, with the password read from Secrets Manager
- HTTPS with ACM and an HTTP-to-HTTPS redirect (needs a domain, which would also enable Route 53)
- SNS email notifications on the CloudWatch alarm
- Single NAT gateway variable for dev, to cut cost
- Variable to switch the database on and off
- Manual-trigger destroy workflow behind the approval gate
- Security scanning in CI (`tfsec` or `checkov`)
- `iam:PolicyARN` condition on the deploy role, and pinning GitHub Actions to commit SHAs

---

## What I learned

- How a VPC, subnet tiers, route tables, NAT, and security groups fit together, and why security groups reference each other instead of IP ranges.
- Why the Auto Scaling health check type matters: `EC2` only notices machine failure, while `ELB` also replaces an application that stopped responding.
- How OIDC replaces stored keys, and how trust policies restrict who can assume a role (repository, branch, environment).
- How least-privilege policies fail in practice, and how to read an `AccessDenied` message to find the exact missing action.
- That an infrastructure claim should be tested: I changed a health check path to prove the failure behavior, forced an RDS failover, and checked connectivity from inside the private network.
- Cost discipline: destroy after every session and verify nothing is left running.
