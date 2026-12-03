# Troubleshooting Log

Real issues I hit while building, deploying, testing, and publishing this project. Each entry follows the same format: **symptom, diagnosis, root cause, fix**.

Account IDs are replaced with `<account-id>`. Times in the activity history are India Standard Time (UTC+05:30).

## Summary

| # | Issue | Area | Root cause in one line |
|---|-------|------|------------------------|
| 1 | Apply denied: `AddTags`, `iam:TagRole` | IAM | Role could create resources but not tag them |
| 2 | RDS `KMSKeyNotAccessibleFault` | IAM, RDS | Encryption and a managed password need KMS and Secrets Manager permissions |
| 3 | `DescribeScalingActivities` denied while waiting on the Auto Scaling group | IAM | Terraform's capacity wait calls a read API the role lacked |
| 4 | `DescribeTargetHealth` denied while waiting on the Auto Scaling group | IAM | Same pattern, different read API |
| 5 | IAM policy editor: syntax errors | IAM | New statements were pasted outside the policy's `Statement` list |
| 6 | `terraform init` 403 on the state bucket, then `CreateVpc` and `CreateRole` denied | IAM | Editing the policy removed the original statements |
| 7 | Application failure test: instances replaced repeatedly | Auto Scaling, ALB | `ELB` health checks replace instances that fail the check |
| 8 | RDS forced failover | RDS | Verification of Multi-AZ |
| 9 | `AccessDenied` calling RDS from inside an instance | IAM | The instance role has no RDS permissions, by design |
| 10 | Terraform commands run from the wrong folder | Terraform | `init`, `plan`, and `destroy` only read `.tf` files in the current folder |
| 11 | `git push` says "Everything up-to-date", then `src refspec ... does not match any` | Git | Changes were not staged, and the branch had never been created |
| 12 | `terraform destroy` fails with `no such host` | Network | DNS lookup for the AWS endpoint failed on the laptop |
| 13 | Account ID still visible in screenshots | Security | Brush-style redaction left gaps, and ARNs appeared in breadcrumbs |

---

## 1. Apply fails: `elasticloadbalancing:AddTags` and `iam:TagRole` denied

**Symptom**
The first pipeline apply failed creating the ALB, the target group, and the EC2 IAM role:
```
AccessDenied: ... is not authorized to perform: elasticloadbalancing:AddTags ...
AccessDenied: ... is not authorized to perform: iam:TagRole ...
```

**Diagnosis**
- The error named the exact action and the deploy role, so this was a permissions problem, not a Terraform code problem.
- The create actions were in the policy, but the tag actions were not.
- The AWS provider applies default tags (`Environment`, `ManagedBy`, `Project`) to every resource, so every create call also tries to tag.

**Root cause**
The deploy role could create load balancers and IAM roles but not tag them.

**Fix**
Added `elasticloadbalancing:AddTags` and `RemoveTags`, and `iam:TagRole`, `UntagRole`, `TagInstanceProfile`, `UntagInstanceProfile` to the deploy policy, then re-ran the failed job. Terraform kept what it had already built and continued.

**Lesson**
With default tags, any role that creates a resource also needs the matching tag permission.

---

## 2. RDS creation fails with `KMSKeyNotAccessibleFault`

**Symptom**
```
KMSKeyNotAccessibleFault: The specified KMS key [null] either doesn't exist,
isn't enabled, or isn't accessible by the current user.
```

**Diagnosis**
The error appeared in the same run as entry 1, right after I enabled `storage_encrypted = true` and `manage_master_user_password = true`. RDS uses KMS and Secrets Manager on behalf of the caller, and the deploy role had permissions for neither.

**Root cause**
The deploy role was not allowed to use KMS or manage the generated secret.

**Fix**
Added two statements:
- KMS actions (`kms:CreateGrant`, `DescribeKey`, `Encrypt`, `Decrypt`, `ReEncrypt*`, `GenerateDataKey*`) with a `kms:ViaService` condition, so they only work through RDS and Secrets Manager in `ap-south-1`.
- Secrets Manager actions scoped to the `rds!*` secrets that RDS creates.

**Lesson**
The `ViaService` condition keeps the role from using KMS directly. I granted only what RDS needs.

---

## 3. Apply fails waiting for the Auto Scaling group: `DescribeScalingActivities` denied

**Symptom**
```
waiting for Auto Scaling Group (...-asg) capacity satisfied: reading scaling activities:
AccessDenied: ... not authorized to perform: autoscaling:DescribeScalingActivities
```

**Diagnosis**
The group's activity history showed both instances launched (capacity 0 to 2), so creation had worked. The failure came from Terraform's wait step, which reads scaling activities to confirm capacity.

**Root cause**
The role could create the group but not call the read APIs Terraform uses while waiting.

**Fix**
Added `autoscaling:DescribeScalingActivities` and the other `autoscaling:Describe*` actions the provider uses to the deploy role, and the matching read actions to the CI role so `terraform plan` would not fail later.

**Note**
A resource that fails during a wait can be marked tainted, so the next plan may show it being replaced.

---

## 4. Apply fails waiting for target health: `DescribeTargetHealth` denied

**Symptom**
```
waiting for Auto Scaling Group (...-asg) capacity satisfied: reading target group instance health:
AccessDenied: ... not authorized to perform: elasticloadbalancing:DescribeTargetHealth
```

**Diagnosis**
Same pattern as entry 3, one step further. The group's health check type is `ELB`, so Terraform waits for instances to be healthy in the target group, and reading that needs `DescribeTargetHealth`.

**Root cause**
The deploy role could create the target group but not read its target health.

**Fix**
Added `elasticloadbalancing:DescribeTargetHealth` (and `DescribeRules`) to the deploy role. The re-run completed and both targets became healthy.

**Lesson**
Tightly scoped policies surface one missing read action per run. Each error names the action, so the fix is mechanical: read it, add only that, re-run.

---

## 5. IAM policy editor shows a syntax error

**Symptom**
The console refused to save the policy after I added new statements.

**Diagnosis**
I had pasted new statements in two wrong ways:
- Bare statements on their own, separated by commas, which are not a complete policy document.
- Statements appended after the policy's closing `]` and `}`, so they sat outside the `Statement` list.

**Root cause**
A policy must be one JSON document with `Version` and a `Statement` list. Anything outside that list is invalid.

**Fix**
Replaced the policy contents with a complete document that contained every statement. For small additions, a separate new inline policy is safer than editing a working one.

**Lesson**
New statements go between the last existing statement and the closing `]`, with a comma after each one except the last.

---

## 6. State bucket 403, then every create call denied

**Symptom**
First, the apply job failed at `terraform init`:
```
Error refreshing state: Unable to access object "terraform.tfstate" in S3 bucket ...:
operation error S3: HeadObject, https response error StatusCode: 403
```
After restoring state access, the apply failed on the first creates:
```
AccessDenied: ... is not authorized to perform: iam:CreateRole
UnauthorizedOperation: ... is not authorized to perform: ec2:CreateVpc
UnauthorizedOperation: ... is not authorized to perform: ec2:AllocateAddress
```

**Diagnosis**
- The role was assumed successfully (credentials loaded), and the CI job on the same state had passed, so OIDC and the trust policy were fine. The problem was the deploy role's permission policy.
- These permissions had worked in an earlier deployment. The only change was my edit to the deploy policy to add the audit statements.

**Root cause**
The edited policy no longer contained the original statements, so state access and the create permissions were gone.

**Fix**
Replaced the policy with a complete version containing every statement (state access, network, security groups, launch templates, IAM, load balancer, Auto Scaling, RDS, CloudWatch, KMS, Secrets Manager, audit), then re-ran. The apply completed.

**Lesson**
After editing a policy, reopen the JSON tab and check that all earlier statements are still there. Keep a private copy of the working policy, because inline policies have no version history.

---

## 7. Application-level failure test: Auto Scaling replaces instances

**Why this test**
The group's health check type is `ELB`. With `EC2`, the group only replaces an instance when the machine fails, so an application that stopped answering would never be replaced. With `ELB`, the load balancer's health check also drives replacement.

**Procedure**
1. Terminated one instance to confirm machine-level replacement.
2. Changed the target group's health check path from `/health` to `/nope`.
3. Watched the target group and the Auto Scaling activity history.
4. Restored the path to `/health`.

**Observed** (screenshots 04, 07, 08)
- Terminated instance: the group took it out of service with the cause "EC2 health check indicating it has been terminated or stopped", and launched a replacement two seconds later (12:44:44 and 12:44:46).
- With the bad path, both targets showed Unhealthy, with "Health checks failed".
- The group terminated instances with the cause "ELB system health check failure" (12:48:59 and 12:54:58) and launched replacements within about two seconds each (12:49:01 and 12:54:59).
- After the path was restored, the targets returned to Healthy.

**Result**
Application-level failure was detected by the load balancer and the group replaced the failing instances automatically.

**Lesson**
While the bad path stayed in place, instances kept being replaced, because every new instance failed the same check. Changing a health check on a live group needs to be reverted quickly, and it is a change made outside Terraform, so a forgotten change would show up as drift.

---

## 8. RDS Multi-AZ forced failover

**Procedure**
Confirmed the standby, then forced a failover:
```
aws rds describe-db-instances --db-instance-identifier <id> --query "DBInstances[].[AvailabilityZone,SecondaryAvailabilityZone,DBInstanceStatus]"
aws rds reboot-db-instance --db-instance-identifier <id> --force-failover
```

**Observed** (screenshots 09, 10)
- The standby existed: primary `ap-south-1b`, secondary `ap-south-1a`, status `available`.
- The RDS events list shows, in the same minute (13:03): the failover requested, the failover started, the instance restarted, and "Multi-AZ instance failover completed".

**Result**
Failover completed and the database returned to `available`.

**Note**
No application connects to the database yet, so this verifies the database tier only.

---

## 9. `AccessDenied` calling RDS from inside an instance

**Symptom**
In a Session Manager shell:
```
aws rds describe-db-instances ...
AccessDenied: User: .../assumed-role/<project>-dev-ec2-role/<instance-id>
is not authorized to perform: rds:DescribeDBInstances
```

**Diagnosis**
The role in the error was the EC2 instance role, not my own user. Commands in a Session Manager session run as the instance's role.

**Root cause**
The instance role only has the CloudWatch agent and SSM policies. It has no RDS permissions.

**Fix**
None needed, because this is intended least privilege. I ran the RDS command from my own credentials, and from the instance I used a plain TCP check that needs no AWS permissions:
```
timeout 5 bash -c '</dev/tcp/<rds-endpoint>/5432' && echo "port 5432 reachable"
```
It printed `port 5432 reachable` (screenshot 14), which verifies routing and the security group chain from the application tier to the database.

---

## 10. Terraform commands run from the wrong folder

**Symptoms**
```
Error: No configuration files
Terraform initialized in an empty directory!
No changes. No objects need to be destroyed.   (and "Destroy complete! Resources: 0 destroyed.")
```

**Diagnosis**
`terraform fmt -recursive` had worked in the same folder, which made it confusing. The current directory was the repo root or `terraform/`, which contain no `.tf` files of their own. The `destroy` message looked like success.

**Root cause**
`init`, `plan`, and `destroy` only read `.tf` files in the current directory. Only `fmt -recursive` searches subfolders.

**Fix**
Run Terraform from the environment folder:
```
cd terraform/environments/dev
terraform init
terraform plan
terraform destroy
```

**Lesson**
A destroy that destroys 0 resources did nothing. Check that the plan lists real resources before typing `yes`, and confirm in the console or CLI afterwards instead of trusting the tool's message.

---

## 11. Git: "Everything up-to-date", then `src refspec ... does not match any`

**Symptoms**
```
git push origin main        ->  Everything up-to-date
git push -u origin day1-updates
error: src refspec day1-updates does not match any
```

**Diagnosis**
- `git commit` had reported "Changes not staged for commit", so nothing was committed and there was nothing to push.
- `git branch` showed only `main`, and my commit was on `main`.

**Root cause**
`git commit` only commits staged files, and the branch had never been created, so there was nothing named `day1-updates` to push.

**Fix**
```
git add -A
git checkout -b day1-updates
git commit -m "..."
git push -u origin day1-updates
```
Working on a branch also kept the pipeline from starting, because the workflow only runs on pushes to `main`.

---

## 12. `terraform destroy` fails with `no such host`

**Symptom**
```
Error: validating provider credentials: retrieving caller identity from STS:
dial tcp: lookup sts.ap-south-1.amazonaws.com: no such host
```

**Diagnosis**
The error came from the network before any AWS call was made, so it was not a permissions or code problem. Nothing had been changed or destroyed.

**Root cause**
The laptop could not resolve the DNS name of the AWS endpoint.

**Fix**
Retried after the connection recovered.

**Lesson**
A tool that cannot reach AWS fails before touching anything. Check connectivity (`nslookup`, `aws sts get-caller-identity`) before retrying a destroy, and do not leave a stack running while troubleshooting.

---

## 13. Account ID still visible in screenshots

**Symptom**
Before publishing screenshots to the public repository, a text-recognition scan found the 12-digit account ID in several edited images.

**Diagnosis**
- Brush-style black scribbles left gaps and slivers of digits.
- The ID also appeared where I did not expect it: ARNs on the page, the S3 breadcrumb, and a bucket name in the page title.

**Root cause**
Manual redaction was incomplete, and ARNs and resource names contain the account ID.

**Fix**
Cropped away the columns and panels that showed it, used solid filled rectangles instead of a brush, then scanned the images again until nothing matched.

**Lesson**
Scan images for the ID before committing them, because an image committed to a public repository stays in the history even if it is deleted later.

---

## Commands I use for diagnosis

```bash
# On an instance (through Session Manager)
systemctl status nginx
curl -I localhost/health
sudo tail -n 50 /var/log/cloud-init-output.log        # did user data run?
timeout 5 bash -c '</dev/tcp/<db-host>/5432' && echo "port 5432 reachable"

# From a workstation
aws sts get-caller-identity
aws autoscaling describe-scaling-activities --auto-scaling-group-name <asg-name> --region ap-south-1
aws elbv2 describe-target-health --target-group-arn <arn> --region ap-south-1
aws rds describe-db-instances --db-instance-identifier <id> --region ap-south-1
```

## General approach


1. Read the exact error. For `AccessDenied`, it names the action, the resource, and the role that made the call.
2. Decide whether it is a code problem or a permissions problem. If the role was assumed, OIDC and the trust policy are fine.
. Change one thing at a time, then re-run.
4. Add only the specific permission that was named, never a wildcard.
5. Verify the result in AWS, not only in the tool's output.
6. Write it down here.

