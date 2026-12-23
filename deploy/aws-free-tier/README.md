# AURA on one small AWS server — about $6/month

One `t4g.small` (ARM, 2 GB) running the gateway, UASR, the React frontend, and Caddy for TLS.
No RDS, no Redis, no load balancer, no NAT gateway. Those four are what
normally turn a "small" AWS deploy into $50–100/month.

**Read the cost section before you start.** The server itself is free until
31 December 2027; its disk, its address and the LLM provider are not.

---

## What actually runs, and what doesn't

The prod stack is eleven services plus Postgres plus Redis and needs more than
2 GB. So this deploys a deliberately reduced topology, sized to fit even a 1 GB
`t3.micro` — and the reduction is honest about what it costs.

| Works | Why it survives the cut |
|---|---|
| Login / signup, JWT auth, tenant isolation | Gateway-native |
| **Ask AURA** — the core analyst loop (NL → SQL → answer → chart) | In-process agents + DuckDB |
| File upload → profile → query | Gateway-native, `/data/uploads` volume |
| Dashboards, saved queries, query history | Gateway-native, SQLite-backed |
| Financial audit + signed certificates | Runs **in-process inside the gateway** (see `CLAUDE.md`) |
| Counterfactual estimators (TMLE, DR-learner, IV-2SLS) | In the gateway too: both backend services run the `causal-runtime` image |
| UASR self-healing | Its own container, 220 MB |
| External verification: `/jwks`, signed tree head, Merkle proofs | Gateway-native |

| Won't work | Why |
|---|---|
| External-DB connectors | Already broken end-to-end before deploy — see the connectors gap in `STATUS.md`. Not a deploy regression. |
| Kafka streaming | Needs the `streaming-runtime` tier and a broker. |
| Distributed scheduler | Gateway now proxies it (`/api/v1/scheduler/*`), but scheduler_service isn't in this profile's docker-compose — the routes have nothing to talk to here. Live only on the full stack (`docker-compose.yml`). |

This table is the point of the file. A deploy that silently 500s on a feature is
worse than one that tells you up front it isn't included.

---

## Prerequisites

1. **A hostname that resolves to the instance.** Let's Encrypt cannot issue a
   certificate for a bare IP, and `shared/config.py` rejects an `http://` CORS
   origin in production — so there is no "just use the IP" shortcut. Free
   option: [DuckDNS](https://duckdns.org) gives you `yourname.duckdns.org`.
2. **Images published to GHCR.** `.github/workflows/cd.yml` builds every image for
   ARM and x86 and pushes them on a merge to `main` or a tag; one tag serves both
   processors. The instance only ever *pulls* — it is too small to compile the
   scientific packages.
3. AWS CLI authenticated (`aws sts get-caller-identity` returns your account).

---

## Step 1 — publish the images

```sh
git tag v0.1.0 && git push origin v0.1.0     # triggers cd.yml
```

This publishes four images for the release — `<version>-base`, `-causal`,
`-streaming`, and `-frontend`. This deploy uses `-causal` and `-frontend`.

To try a change on a server before it is merged, run the workflow on its branch
(`gh workflow run cd.yml --ref <branch>`): the images appear under the branch's
name with `/` written as `-`, which is then the server's `AURA_TAG`.

**Leave the package private.** The backend image contains the full application
source, so flipping the package to public publishes the codebase to anyone who
runs `docker pull`. Instead create a read-only token at

    https://github.com/settings/tokens/new?scopes=read:packages

with **only** the `read:packages` scope, and put it in `.env` as `GHCR_TOKEN`.
Step 3 logs in with it.

Verify before provisioning — an anonymous manifest request must 403 (proving
the package is private) while an authenticated one returns 200:

```sh
curl -s -o /dev/null -w "%{http_code}\n" -u "$GHCR_USER:$GHCR_TOKEN" \
  -H "Accept: application/vnd.oci.image.index.v1+json" \
  https://ghcr.io/v2/<owner>/aura/manifests/0.1.1-causal
```

## Step 2 — launch the instance

```sh
# Security group: SSH from your IP only, HTTP/HTTPS from anywhere.
aws ec2 create-security-group --group-name aura-sg \
  --description "AURA free tier" --query GroupId --output text
# -> sg-xxxx ; use it below

MYIP=$(curl -s https://checkip.amazonaws.com)
aws ec2 authorize-security-group-ingress --group-id sg-xxxx \
  --protocol tcp --port 22 --cidr ${MYIP}/32
aws ec2 authorize-security-group-ingress --group-id sg-xxxx \
  --protocol tcp --port 80 --cidr 0.0.0.0/0
aws ec2 authorize-security-group-ingress --group-id sg-xxxx \
  --protocol tcp --port 443 --cidr 0.0.0.0/0

aws ec2 create-key-pair --key-name aura --query KeyMaterial \
  --output text > ~/.ssh/aura.pem && chmod 400 ~/.ssh/aura.pem

aws ec2 run-instances \
  --image-id resolve:ssm:/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64 \
  --instance-type t4g.small \
  --key-name aura --security-group-ids sg-xxxx \
  --block-device-mappings 'DeviceName=/dev/xvda,Ebs={VolumeSize=20,VolumeType=gp3,Encrypted=true}' \
  --metadata-options HttpTokens=required,HttpPutResponseHopLimit=2 \
  --user-data file://bootstrap.sh \
  --tag-specifications 'ResourceType=instance,Tags=[{Key=Name,Value=aura}]'
```

20 GB holds two releases of the images (a deploy keeps the previous one for a
day), a week of local backups and room to spare. A volume can be grown while the
server runs, never shrunk.

Point your DuckDNS record at the public IP now, **before** first boot, so
Caddy's certificate request succeeds on the first try. Let's Encrypt applies
an escalating backoff to repeated failures, which turns a 30-second mistake
into an hour of waiting.

## Step 3 — configure and start

```sh
ssh -i ~/.ssh/aura.pem ec2-user@<public-ip>
cd /opt/aura/deploy/aws-free-tier
cp .env.example .env && vi .env          # fill every blank; see the file's comments

# Authenticate to GHCR before the first pull — the images are private.
# --password-stdin keeps the token out of shell history and the process list.
set -a && . ./.env && set +a
echo "$GHCR_TOKEN" | docker login ghcr.io -u "$GHCR_USER" --password-stdin

docker compose up -d
docker compose logs -f api_gateway       # first boot is slow: ML imports
```

Then open `https://yourname.duckdns.org`.

---

## Cost — the honest version

us-east-1 list prices, December 2026, for an account past its first year:

| Item | Cost |
|---|---|
| t4g.small, 750 h/month | $0 until 31 December 2027 (the T4g free trial, open to every account), then about $12 |
| 20 GB gp3 EBS | $1.60 |
| Public IPv4 address | $3.65 |
| Backups in S3 | cents |
| Data transfer at zero users | $0 |
| RDS / Redis / ALB / NAT | $0 — **not used, by design** |
| **LLM API calls** | **Not $0.** The real bill. |

Two things that will surprise you if nobody says them out loud:

- **The trial ends, and sustained load is billed even during it.** From January
  2028 the instance costs its full price. Until then, processor use above the
  instance's baseline is charged unless its credit mode is `standard`
  (`aws ec2 modify-instance-credit-specification`), which slows it down instead.
  Set a billing alarm today: `aws budgets create-budget` or the console's
  Billing → Budgets.
- **One instance means one point of failure.** No autoscaling, no multi-AZ,
  and a stop/start changes the public IP unless you attach an Elastic IP
  (the same price as any public IPv4 address, attached or idle). This is the
  correct trade for a zero-user demo and the wrong one for a customer.

## Operating it

```sh
docker compose logs -f api_gateway     # logs
./redeploy.sh                          # bring the box to origin/main + latest images (see below)
docker stats --no-stream               # memory headroom — the number that matters
```

### Redeploying

`AURA_TAG=latest` — `cd.yml` builds and pushes a fresh `latest-*` image on
every merge to `main`, but that alone never reaches this box on its own. A
full redeploy is really two independent steps (pull this repo for
`docker-compose.yml`/`Caddyfile` changes, then pull+recreate the containers
for new images) — doing only one half is exactly how the box went 15 days
stale in 2026-08-31/09-02 (see `docs/BUG_REGISTRY.md` BUG-015: an `.env` tag
fix landed without the matching `git checkout`, so new services and env vars
silently couldn't exist). `redeploy.sh` does both atomically and refuses to
leave a half-applied deploy:

```sh
./redeploy.sh                # deploy origin/main
./redeploy.sh v0.1.5         # deploy a specific tag/branch/commit
```

This box polls it via cron every 15 minutes (still no push-based CI/CD —
this is pull-based, so the worst-case staleness is now ~15 minutes, not
weeks). Idempotent by construction: `git checkout` onto an unchanged ref and
`docker compose up -d` against unchanged images/config are both no-ops, so
running it constantly does not restart healthy containers or cause
unnecessary downtime. `flock -n` skips a run outright rather than queuing if
a previous run is still in flight (a slow image pull, say), so runs never
stack up:

```sh
crontab -l   # confirm what's actually scheduled -- don't trust this README
*/15 * * * * flock -n /tmp/aura-redeploy.lock /opt/aura/deploy/aws-free-tier/redeploy.sh >> /opt/aura/deploy/aws-free-tier/redeploy.log 2>&1
```

`bootstrap.sh` installs cron but neither job: they need `.env` and a first start.

If the gateway OOM-loops, check `docker stats` first. The usual cause is a
`--workers` value above 1.

### Backups

Every durable thing this deployment has — the five SQLite databases, the ED25519
signing keys, every uploaded dataset, the webhook subscriptions, what streaming
pipelines wrote and held, and the tamper-evident audit hash chain — lives in one
unreplicated volume. `docker compose down -v`, a stray
`docker volume rm`, or an EBS failure loses all of it at once.

```sh
./backup.sh                                    # writes ./backups/<UTC timestamp>/
AURA_S3_BACKUP_BUCKET=my-bucket ./backup.sh    # also syncs off the box
```

Install it as a daily cron entry — a backup nobody runs is not a backup.
The path below must match wherever this repo is actually checked out on the box
(confirm with `pwd`, not this example):

```sh
15 3 * * * cd /opt/aura/deploy/aws-free-tier && AURA_S3_BACKUP_BUCKET=my-bucket ./backup.sh >> backup.log 2>&1
```

The databases are copied with SQLite's online backup API, not `cp`: copying a
live `.db` can capture a torn write and produce a file that opens fine and is
subtly corrupt. Each copy is then re-opened and `PRAGMA integrity_check`ed, so a
failed backup fails loudly instead of leaving a bad file you trust.
`uasr.duckdb` is the one exception — DuckDB has no online-backup API, so it is
copied as a plain file and is only crash-consistent. That is acceptable solely
because it holds drift baselines the detector relearns from live data; nothing
irreplaceable is in it.

To restore, stop the stack first — writing a database file under a live process
recreates the corruption you were avoiding, and the script refuses to run while
containers are up:

```sh
docker compose down
./backup.sh --restore 20260821T031500Z
docker compose up -d
```

### Restore drill

A backup nobody has restored is a guess. `restore-drill.sh` restores the newest offsite backup onto a
throwaway instance and checks it: the manual drill of 2026-11-26 (it found BUG-593) as one repeatable
command. Run it from a workstation with an admin AWS session (`aws sts get-caller-identity` works):

```sh
./restore-drill.sh --prod-instance i-0123456789abcdef0      # newest backup in s3://aura-backups-<account>
./restore-drill.sh --prod-instance i-0123456789abcdef0 --bucket my-backups --stamp 20261126T031500Z --region us-east-1
```

`--prod-instance` is only *described*, so the drill lands in the same subnet and VPC; nothing is ever
sent to it. The report is saved to `./restore-drill-<stamp>.log` (git-ignored). Exit status: `0` passed,
`1` failed or could not complete, `2` bad usage, `3` teardown left something behind (named in the output).

**What it proves.** On a fresh t4g.small it clones the repo, pulls `.env` from SSM (`/aura/prod/env`) and
the backup from S3, restores with the documented `./backup.sh --restore`, starts the gateway and UASR,
and requires all of these to pass:

| Check | Passes when |
|---|---|
| `network_internal` | the compose network is `internal: true` before anything is restored, every app container sits on internal networks only, and the app cannot reach the internet |
| `restore` | `backup.sh --restore` succeeds |
| `health` | `/health` answers 200 `healthy` |
| `db_integrity` | every database in the backup was restored and passes `PRAGMA integrity_check` |
| `ledger_chains` | every tenant's audit-ledger hash chain verifies |
| `live_checks` | `scripts/verify_live_deployment.py` passes, apart from the expected failures below |

Reported but not gating: saved connection passwords that fail to decrypt with the restored `.env`, the
signing-key round trip, file counts. The report holds counts and names only, never a secret.

**Isolation.** The restored app cannot reach customer databases, webhooks, streams or LLM providers. Its
network is `internal: true`: the drill aborts before restoring unless Docker confirms it, and
`COMPOSE_FILE` is exported before the first compose call so `backup.sh --restore` uses it too. The
self-healing loop is off, and the running app is probed for a route out and stopped if it has one. The
instance has no inbound rules and no SSH key (SSM only), requires IMDSv2 and has an encrypted volume.
Its role is read-only: the backup bucket and that one SSM parameter, plus the managed
`AmazonSSMManagedInstanceCore` policy the SSM agent needs. A dead-man `shutdown -h +150` terminates the
instance even if your workstation dies; otherwise the instance, profile, role and security group are
deleted on every exit, Ctrl-C included.

**Expected offline failures.** With no route out, `chat` and `pipeline_generate` (they call an LLM
provider), `webhooks` (its test delivery posts to an external URL) and `backup_fresh` (the
`backup_status.json` that `backup.sh` writes on the live box is not part of a backup) fail by design.
They are reported and do not fail the drill; any *other* failing live check does. The list is
`EXPECTED_OFFLINE` in `restore-drill-checks.py`.

**Cost.** One or two cents a run (30 GB of gp3 and a public IPv4 address, billed per second while the drill
runs; the t4g.small counts against the free trial's hours).

### Rolling back a bad deploy

`.env` pins `AURA_TAG=latest` (moving), so rolling back means checking out the
last known-good git ref AND its matching image tag together — `redeploy.sh`
does both atomically, same as a forward deploy:

```sh
./redeploy.sh v0.1.4                              # last known-good release tag, or...
sed -i 's/^AURA_TAG=.*/AURA_TAG=v0.1.4/' .env && ./redeploy.sh v0.1.4   # if that tag's images aren't under `latest`
```
