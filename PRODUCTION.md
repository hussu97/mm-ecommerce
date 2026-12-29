# Production Deployment Guide — Melting Moments Ecommerce

## Contents

Step 13 is 680 lines — over half this file — and 13c is the secrets table
the five-place checklist in `CLAUDE.md` points at. Jump straight there.

- [Architecture](#architecture)
- [Monthly Cost Estimate](#monthly-cost-estimate)
- [Prerequisites](#prerequisites)
- [Step 1: GCP Project + Billing](#step-1-gcp-project--billing)
- [Step 2: Create Compute Engine VM](#step-2-create-compute-engine-vm)
- [Step 3: Configure GCP Firewall Rules](#step-3-configure-gcp-firewall-rules)
- [Step 4: SSH into VM, Install Dependencies](#step-4-ssh-into-vm-install-dependencies)
- [Step 5: Clone Repo + Configure Environment](#step-5-clone-repo--configure-environment)
- [Step 6: Launch Backend Services](#step-6-launch-backend-services)
- [Step 7: Issue SSL Certificates](#step-7-issue-ssl-certificates)
- [Step 8: GCP Cloud Storage Bucket (offsite backups)](#step-8-gcp-cloud-storage-bucket-offsite-backups)
- [Step 8b: Boot-Disk Snapshot Schedule](#step-8b-boot-disk-snapshot-schedule)
- [Step 9: Schedule Automated Backups (Cron)](#step-9-schedule-automated-backups-cron)
- [Step 10: Vercel — Web Storefront](#step-10-vercel--web-storefront)
- [Step 11: Vercel — Admin Panel](#step-11-vercel--admin-panel)
- [Step 11b: Cloudflare R2 (Media Storage)](#step-11b-cloudflare-r2-media-storage)
- [Step 11c: Sentry Error Monitoring](#step-11c-sentry-error-monitoring)
- [Step 12: DNS Configuration](#step-12-dns-configuration)
- [Step 13: SSH Key Setup + GitHub Actions Secrets](#step-13-ssh-key-setup--github-actions-secrets)
  - [13a: Generate a dedicated deploy key](#13a-generate-a-dedicated-deploy-key)
  - [13b: Add the public key to GCP VM metadata](#13b-add-the-public-key-to-gcp-vm-metadata)
  - [13c: Add secrets to GitHub Actions](#13c-add-secrets-to-github-actions)
    - [SSH connection](#ssh-connection)
    - [App](#app)
    - [Database](#database)
    - [Security](#security)
    - [CORS & allowed hosts](#cors--allowed-hosts)
    - [pos.meltingmomentscakes.com](#posmeltingmomentscakescom)
    - [Stripe](#stripe)
    - [Ziina (second card gateway — **not live**)](#ziina-second-card-gateway--not-live)
    - [Paymob (third card gateway — **not live**)](#paymob-third-card-gateway--not-live)
    - [Email (Resend)](#email-resend)
    - [Cloudflare R2 (media storage)](#cloudflare-r2-media-storage)
    - [BNPL — Tabby](#bnpl--tabby)
    - [BNPL — Tamara](#bnpl--tamara)
    - [Courier — Lalamove](#courier--lalamove)
    - [Cloudflare Turnstile — the bot check on signup](#cloudflare-turnstile--the-bot-check-on-signup)
    - [Courier — noon Send (Rider-on-Demand)](#courier--noon-send-rider-on-demand)
    - [GrubOps (aggregator out-of-stock sync)](#grubops-aggregator-out-of-stock-sync)
    - [Slider (the third courier)](#slider-the-third-courier)
    - [Apple Push — waking the POS registers](#apple-push--waking-the-pos-registers)
    - [Frontend URLs (used in email templates & CORS)](#frontend-urls-used-in-email-templates--cors)
    - [Backups & Observability](#backups--observability)
    - [Log retention](#log-retention)
    - [Timeouts and tuning](#timeouts-and-tuning)
    - [Analytics (optional — leave empty to disable)](#analytics-optional--leave-empty-to-disable)
- [Step 14: Post-Deployment Smoke Test](#step-14-post-deployment-smoke-test)
- [Ongoing Maintenance](#ongoing-maintenance)

## Architecture

```
Internet
├── meltingmomentscakes.com        → Vercel (web storefront)
├── admin.meltingmomentscakes.com  → Vercel (admin panel)
├── api.meltingmomentscakes.com    → GCP VM: FastAPI via Nginx + SSL
├── pos.meltingmomentscakes.com    → GCP VM: the register API, its own app + container
└── storage.googleapis.com        → Google Cloud Storage (object storage)
```

**GCP VM** (e2-small, 2 vCPU shared, 2 GB RAM) runs:
- PostgreSQL 16
- Redis 7 (response caching)
- FastAPI (Uvicorn) — the storefront/admin API
- FastAPI (Uvicorn) — the register API (`app.pos_main`), a narrower route table
- Nginx (reverse proxy for `api.*` and `pos.*`)
- Certbot (SSL for both)
- 2 GB swapfile — an e2-small has no headroom for a resident Chrome or a second API process overlapping a deploy

**Vercel** hosts both Next.js apps — free Hobby plan, global CDN, automatic deployments on push to `main`.

---

## Monthly Cost Estimate

| Service | Provider | Plan | Est. $/mo |
|---------|----------|------|-----------|
| Web storefront (Next.js) | Vercel | Hobby (free) | $0 |
| Admin panel (Next.js) | Vercel | Hobby (free, same account) | $0 |
| Backend VM (e2-small) | GCP Compute Engine | On-demand + sustained discount | ~$4 |
| Boot disk (20 GB SSD) | GCP Persistent Disk | Standard SSD | ~$5 |
| Database backups | GCP Cloud Storage | Standard, ~2 GB, 90-day lifecycle | ~$0.05 |
| Boot-disk snapshots | GCP Compute | Daily, 14-day retention, incremental | ~$0.50 |
| Network egress | GCP | ~2.3 GB/mo (measured 2026-08-21) | ~$0.20 |
| Media storage | Cloudflare R2 | Free tier (10 GB) | $0 |
| SSL certificates | Let's Encrypt | Free | $0 |
| Analytics | Umami Cloud | Free tier | $0 |
| **Total** | | | **~$10–11/mo** |

---

## Prerequisites

- [ ] GCP account with billing enabled
- [ ] Domain registered and pointing to Cloudflare (for DNS management)
- [ ] Cloudflare R2 bucket created (`melting-moments-cakes`, public access enabled)
- [ ] Stripe account with live API keys + webhook configured
- [ ] Resend account with verified sending domain
- [ ] Vercel account (free Hobby plan is sufficient)
- [ ] GitHub repository with this codebase
- [ ] Local `gcloud` CLI installed (for initial setup)

---

## Step 1: GCP Project + Billing

1. Go to [console.cloud.google.com](https://console.cloud.google.com) and create a new project: `melting-moments-cakes`
2. Enable billing for the project
3. Enable the Compute Engine API:
   ```
   gcloud services enable compute.googleapis.com --project=melting-moments-cakes
   ```

---

## Step 2: Create Compute Engine VM

```bash
gcloud compute instances create mm-backend \
  --project=melting-moments-cakes \
  --zone=me-central1-a \
  --machine-type=e2-small \
  --image-family=debian-12 \
  --image-project=debian-cloud \
  --boot-disk-size=20GB \
  --boot-disk-type=pd-ssd \
  --tags=http-server,https-server \
  --scopes=cloud-platform
```

> **Zone choice:** `me-central1-a` (Doha, Qatar) is closest to the UAE. Alternatively use `europe-west1` for slightly lower cost if latency is acceptable.

Note the **External IP** assigned — you'll need it for DNS.

---

## Step 3: Configure GCP Firewall Rules

```bash
# Allow HTTP (for Certbot challenge) and HTTPS
gcloud compute firewall-rules create allow-http-https \
  --project=melting-moments-cakes \
  --allow=tcp:80,tcp:443 \
  --target-tags=http-server,https-server \
  --description="Allow web traffic"

# SSH is already open by default (tcp:22)
```

---

## Step 4: SSH into VM, Install Dependencies

```bash
# SSH via gcloud (handles key management automatically)
gcloud compute ssh mm-backend --project=melting-moments-cakes --zone=me-central1-a
```

Inside the VM:

```bash
# Update packages
sudo apt-get update && sudo apt-get upgrade -y

# Install Docker
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER
newgrp docker

# Install Docker Compose plugin (included with Docker >=24)
docker compose version  # verify

# Install gcloud CLI (for gsutil)
curl https://sdk.cloud.google.com | bash
exec -l $SHELL
gcloud init  # follow prompts; select project melting-moments-cakes
```

---

## Step 5: Clone Repo + Configure Environment

```bash
sudo mkdir -p /opt/melting-moments-cakes
sudo chown $USER:$USER /opt/melting-moments-cakes

git clone https://github.com/your-org/melting-moments-cakes.git /opt/melting-moments-cakes
cd /opt/melting-moments-cakes
```

> **No manual `.env` editing needed.** The `deploy.yml` workflow writes `/opt/melting-moments-cakes/.env` automatically on every deploy, sourcing all values from GitHub Actions secrets (see Step 13c). Before your first deploy, add all secrets to GitHub first.

---

## Step 6: Launch Backend Services

```bash
cd /opt/melting-moments-cakes

# Pull base images + build API
docker compose -f docker-compose.prod.yml pull
docker compose -f docker-compose.prod.yml build api

# Start all backend services
docker compose -f docker-compose.prod.yml up -d

# Verify all containers are running
docker compose -f docker-compose.prod.yml ps

# Run migrations + seed admin user
# The chain is linear and has exactly one head — `test_migration_chain.py`
# asserts it on every PR. "Multiple head revisions" here means two migrations
# were written against the same parent and one of them needs re-parenting; do
# not `alembic merge heads`, which would make the branch permanent.
docker compose -f docker-compose.prod.yml exec api alembic upgrade head
docker compose -f docker-compose.prod.yml exec api python -m scripts.seed_db
```

Expected running services: `redis`, `postgres`, `api`, `nginx`, `certbot`

---

## Step 7: Issue SSL Certificates

Wait until DNS is pointing `api.*` to the VM IP (Step 12 first).

```bash
cd /opt/melting-moments-cakes

# Issue cert for api subdomain
docker compose -f docker-compose.prod.yml run --rm certbot certonly \
  --webroot -w /var/www/certbot \
  -d api.meltingmomentscakes.com

# Reload nginx to pick up certs
docker compose -f docker-compose.prod.yml exec nginx nginx -s reload
```

Verify: `curl https://api.meltingmomentscakes.com/health` should return `{"status": "ok"}`.

---

## Step 8: GCP Cloud Storage Bucket (offsite backups)

> **History.** Everything in this step was documented from the start and *none of
> it was ever run*. The 2026-08-21 audit found no bucket in the project, no
> `mm-backup-sa`, and therefore not one offsite copy of the database in the five
> months the shop had been live — while `BACKUP_GCS_BUCKET` sat in `.env` looking
> like it was working. The commands below are the ones that were actually run.

```bash
gcloud storage buckets create gs://melting-moments-cakes-backups \
  --project=melting-moments-cakes \
  --location=me-central1 \
  --default-storage-class=STANDARD \
  --uniform-bucket-level-access \
  --public-access-prevention

# Local retention is 7 days; offsite keeps 90, then ages out on its own so the
# bucket cannot quietly become a bill.
cat > lifecycle.json <<'EOF'
{"rule": [{"action": {"type": "Delete"}, "condition": {"age": 90}}]}
EOF
gcloud storage buckets update gs://melting-moments-cakes-backups \
  --lifecycle-file=lifecycle.json
```

**No dedicated service account.** This step used to create `mm-backup-sa` and
re-attach it to the VM — which requires stopping the instance. That was not done,
and it is not necessary: the VM runs as the project's default compute service
account (`136865397988-compute@developer.gserviceaccount.com`). Since
2026-11-11 that account no longer holds `roles/editor` (see "Service account
access" below); on this bucket it has `roles/storage.objectUser` +
`roles/storage.bucketViewer`, which `backup-db.sh` needs to upload, list and
prune. Verified end-to-end after the change.

`objectUser` can still delete, because the script's rotation prunes old dumps
from the VM. Making the offsite copies undeletable from the VM means moving the
prune off the VM (lifecycle rule) and dropping to `roles/storage.objectCreator`.

`BACKUP_GCS_BUCKET=melting-moments-cakes-backups` is already set in `.env`.

---

## Step 8a: Backup Encryption (age)

Every dump is a full copy of the customer database — names, phone numbers,
addresses, order history. Until P1-5 those dumps sat as plain `pg_dump | gzip`
files on the VM's disk (and therefore in every boot-disk snapshot) and in the
backups bucket, readable by anything holding `roles/editor` on the project.

`scripts/backup-db.sh` now encrypts each dump with [age](https://age-encryption.org)
to a **public** key before it is kept or uploaded, producing
`mm_ecommerce_<timestamp>.sql.gz.age`. Encryption is asymmetric on purpose: the VM
only ever holds the public recipient, so it can write backups but cannot read
them. Reading one needs the private **identity**, which never touches the VM,
GitHub or GCP.

### Generate the key pair (once, on the owner's own machine)

```bash
brew install age            # macOS; Debian/Ubuntu: sudo apt-get install -y age
age-keygen -o mm-backup-identity.txt
# prints:  Public key: age1qyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqs...
```

`mm-backup-identity.txt` is the **private key**. Custody rules:

- Store it in the password manager (as a secure note — the whole file, including
  the `# created:` and `# public key:` comment lines), and keep a second offline
  copy (e.g. printed, or on an encrypted USB stick in a different place).
  **Losing it makes every encrypted backup unrecoverable** — there is no reset.
- Never put it on the VM's persistent disk, in the repo, in a GitHub secret, in
  GCS, or in a Claude cloud session. Delete the local file once it is stored.
- Optional but recommended: generate a second "break-glass" key pair held by a
  different person/place and list both public keys (comma-separated, no spaces) in the
  secret, so either identity can decrypt.

### Switch it on

1. `gh secret set BACKUP_AGE_RECIPIENT --repo hussu97/mm-ecommerce` and paste
   only the `age1…` **public** key (several: comma-separated, no spaces — `.env`
   is sourced by the backup script, so a space would cut the value short).
2. Redeploy (any push to `main`, or re-run the latest **Deploy to Production**
   run) — a secret does nothing until the deploy rewrites `.env` on the VM. That
   deploy also installs the `age` package on the VM if it is missing (needs the
   deploy user's passwordless sudo; otherwise run `sudo apt-get install -y age`
   once by hand).
3. Prove it, the way cron runs it (Step 9's `env -i` command), then:

   ```bash
   ls -l /opt/melting-moments-cakes/backups/        # newest is *.sql.gz.age
   gcloud storage ls -l gs://melting-moments-cakes-backups/backups/
   ```

   and do one scratch restore with the identity (Step 9) — a backup nobody has
   decrypted is a hypothesis.

### How it fails

The script never fails a deploy because of encryption — it runs as the
pre-migration backup, and a non-zero exit there aborts the deploy.

| State | Local copy | Offsite copy |
|---|---|---|
| `BACKUP_AGE_RECIPIENT` empty | plaintext `.sql.gz` (as before) | uploaded; `::warning::` printed |
| set, `age` not installed | plaintext `.sql.gz` (protects the migration) | **not uploaded**; `::error::` |
| set, `age` errors (bad key) | plaintext `.sql.gz` | **not uploaded**; `::error::` |
| set, works | `.sql.gz.age` only; plaintext deleted | `.sql.gz.age` uploaded |

Rotation is unchanged: plain and encrypted dumps are counted together against
`KEEP_BACKUPS` (5), both locally and in GCS, so pre-encryption plaintext dumps age
out within five runs of switching on. If a plaintext one must go sooner, delete it
by hand.

### Decrypting

```bash
age -d -i mm-backup-identity.txt mm_ecommerce_<ts>.sql.gz.age | gunzip | psql …
```

Preferred: decrypt on the owner's machine and stream the result, so the identity
never leaves it:

```bash
gcloud storage cat gs://melting-moments-cakes-backups/backups/<file>.sql.gz.age \
  | age -d -i ~/mm-backup-identity.txt \
  | ssh <VM> 'cat > /tmp/restore.sql.gz && chmod 600 /tmp/restore.sql.gz'
# …then restore from /tmp/restore.sql.gz (Step 9 / scripts/restore-db.sh) and delete it.
```

If the identity has to be on the VM, keep it in RAM-backed `/dev/shm`, use it,
and remove it:

```bash
# from the owner's machine:
scp ~/mm-backup-identity.txt <VM>:/dev/shm/mm-backup-identity.txt
# on the VM:
chmod 600 /dev/shm/mm-backup-identity.txt
AGE_IDENTITY=/dev/shm/mm-backup-identity.txt \
  bash scripts/restore-db.sh backups/mm_ecommerce_<ts>.sql.gz.age
shred -u /dev/shm/mm-backup-identity.txt
```

---

## Step 8b: Boot-Disk Snapshot Schedule

The database dump protects against a bad migration. It does not protect against
losing the VM, and until 2026-08-21 nothing did — the project had zero snapshots
and no schedule, so the dumps and the volume they came from shared one disk.

```bash
gcloud compute resource-policies create snapshot-schedule mm-backend-daily-snapshot \
  --project=melting-moments-cakes \
  --region=me-central1 \
  --max-retention-days=14 \
  --on-source-disk-delete=keep-auto-snapshots \
  --daily-schedule \
  --start-time=03:00 \
  --storage-location=me-central1

gcloud compute disks add-resource-policies mm-backend \
  --project=melting-moments-cakes \
  --zone=me-central1-a \
  --resource-policies=mm-backend-daily-snapshot
```

03:00 UTC is deliberate: it is an hour after the backup cron in Step 9, so every
snapshot contains a dump taken that morning.

---

## Step 9: Schedule Automated Backups (Cron)

> **History.** This too was documented and never installed. `crontab -l` was empty
> for both users until 2026-08-21. Backups happened only because `deploy.yml` takes
> one before migrating, which hid the gap behind a busy deploy cadence — a quiet
> week was a week with no backup at all.

The crontab belongs to **`hussainabbasi786110`**, the user the deploy runs as and
the owner of `backups/`. `crontab -e` as whoever you happen to be logged in as is
how this gets installed into the wrong account and silently never runs:

```bash
sudo crontab -u hussainabbasi786110 -e
```

```
0 2 * * * DEPLOY_DIR=/opt/melting-moments-cakes /opt/melting-moments-cakes/scripts/backup-db.sh >> /var/log/mm-backup.log 2>&1
```

`/var/log/mm-backup.log` must exist and be owned by that user, and is rotated
weekly by `/etc/logrotate.d/mm-backup` (8 weeks, compressed).

**Test it the way cron will run it, not the way your shell will.** The difference
is the whole reason the GCS upload never worked: `gcloud` lives in a home
directory and is put on `PATH` by `.bashrc`, which non-interactive shells do not
source. `backup-db.sh` now finds the SDK itself, and this is the check that proves
it:

```bash
sudo -u hussainabbasi786110 env -i \
  HOME=/home/hussainabbasi786110 PATH=/usr/bin:/bin SHELL=/bin/sh \
  DEPLOY_DIR=/opt/melting-moments-cakes \
  /bin/sh -c /opt/melting-moments-cakes/scripts/backup-db.sh

# The only proof that counts:
gcloud storage ls -l gs://melting-moments-cakes-backups/backups/
```

A backup that has never been restored is a hypothesis. To test one:

```bash
# Encrypted (.sql.gz.age, Step 8a): decrypt on the owner's machine and stream
# the plaintext over, so the identity never reaches the VM:
gcloud storage cat gs://melting-moments-cakes-backups/backups/<file>.sql.gz.age \
  | age -d -i ~/mm-backup-identity.txt | ssh <VM> 'cat > /tmp/t.sql.gz'
# Pre-encryption (.sql.gz): on the VM,
#   gcloud storage cp gs://melting-moments-cakes-backups/backups/<file>.sql.gz /tmp/t.sql.gz
docker exec melting-moments-cakes-postgres-1 psql -U mm_user -d postgres -c "CREATE DATABASE restore_test;"
gunzip -c /tmp/t.sql.gz | docker exec -i melting-moments-cakes-postgres-1 psql -U mm_user -d restore_test -q
rm -f /tmp/t.sql.gz
# compare row counts against the live database, then:
docker exec melting-moments-cakes-postgres-1 psql -U mm_user -d postgres -c "DROP DATABASE restore_test;"
```

### Monthly scratch-restore drill (F-OPS-8)

The block above is not a once-off — a bucket full of dumps nobody has ever
restored is exactly the state this section used to leave things in, and the
only way to know a backup is actually restorable is to restore it. **On the
first working day of every month**, whoever is on call:

1. Picks the newest file under `gs://melting-moments-cakes-backups/backups/`.
   Once encryption is on this is a `.sql.gz.age`, and decrypting it is part of
   the drill — it is the only regular proof that the offline identity still
   exists and still matches `BACKUP_AGE_RECIPIENT`.
2. Runs the commands above against `restore_test` — a scratch database
   alongside the live one, never `mm_ecommerce` itself. This is deliberately
   NOT `scripts/restore-db.sh`: that script (rewritten under F-OPS-8) drops
   and recreates `${POSTGRES_DB}` and stops every writer service first — the
   right tool for an actual emergency, and much too destructive to run every
   month as a drill against production.
3. Spot-checks the restored `restore_test`: `SELECT count(*) FROM orders;`
   against the live database's count (should be close — the backup is at
   most a day old), and `SELECT version_num FROM alembic_version;` (should
   match `alembic current` on the live database at the time the backup was
   taken).
4. Drops `restore_test` and records the date + row counts somewhere the next
   person doing this drill will see it — there is no dashboard for this, so
   the record IS the evidence it happened.

There is nothing in this stack that runs this on a schedule — no cron
triggers it, no CI job checks it ran. It is a **human process**, not
automation, and belongs on whoever owns on-call's calendar as a recurring
monthly reminder, the same way the crontab install above needed a human to
actually do it once `crontab -l` was found empty.

---

## Step 10: Vercel — Web Storefront

1. Go to [vercel.com](https://vercel.com) and sign in with GitHub
2. Click **Add New Project** → import `melting-moments-cakes`
3. Configure:
   - **Framework Preset**: Next.js
   - **Root Directory**: `apps/web`
   - **Build Command**: `cd ../.. && pnpm build --filter=web`
   - **Output Directory**: `.next`
4. Add **Environment Variables**:
   ```
   NEXT_PUBLIC_SITE_URL=https://meltingmomentscakes.com
   NEXT_PUBLIC_API_URL=https://api.meltingmomentscakes.com/api/v1
   NEXT_PUBLIC_STRIPE_PUBLISHABLE_KEY=pk_live_CHANGE_ME
   NEXT_PUBLIC_SUPPORTED_LOCALES=en,ar
   NEXT_PUBLIC_UMAMI_WEBSITE_ID=<from Umami Cloud dashboard>
   NEXT_PUBLIC_CLARITY_PROJECT_ID=<from clarity.microsoft.com → Settings → Overview>
   ```
   > `NEXT_PUBLIC_CLARITY_PROJECT_ID` turns on Microsoft Clarity — session
   > recordings and heatmaps. Public by design, like the Umami website ID: it
   > identifies the project and authorises nothing, and there is no secret half
   > to set on the API or in GitHub Actions. Leave it empty and the storefront
   > renders no script, makes no request and sets no cookie. Setup and the
   > dashboard configuration it expects — masking above all — are in
   > `docs/microsoft-clarity-setup.md`; read the Privacy section before turning
   > it on, because unlike Umami this one records the page.
   > Do **not** add `NEXT_PUBLIC_UMAMI_URL`. The analytics paths are internal to
   > the storefront and hard-coded in `app/layout.tsx`; a stale value here once
   > pointed the tracker at a 404 and stopped analytics dead. If the project
   > still has one set, remove it.
   > `PAYMOB_APPLE_DOMAIN_ASSOCIATION` — **leave unset in production.** The
   > Apple Pay domain association file Paymob issues for its Apple Pay
   > integration, served by the storefront so Apple can verify the domain. It
   > only matters once Paymob's Apple Pay is being signed off, and whether it
   > can coexist with Stripe's own Apple Pay domain verification is on the
   > Paymob go-live checklist in Step 13c. Server-only (no `NEXT_PUBLIC_`).
   > Sentry env vars (`NEXT_PUBLIC_SENTRY_DSN`, `SENTRY_AUTH_TOKEN`, `SENTRY_ORG`, `SENTRY_PROJECT`) are added separately — see **Step 11c**.
5. Click **Deploy** and note the preview URL (e.g. `melting-moments-cakes-web.vercel.app`)
6. Once confirmed working, go to **Settings → Domains** → add `meltingmomentscakes.com`

---

## Step 11: Vercel — Admin Panel

1. In the same Vercel account, click **Add New Project** → import `melting-moments-cakes` again
2. Configure:
   - **Framework Preset**: Next.js
   - **Root Directory**: `apps/admin`
   - **Build Command**: `cd ../.. && pnpm build --filter=admin`
   - **Output Directory**: `.next`
3. Add **Environment Variables**:
   ```
   NEXT_PUBLIC_API_URL=/api/v1
   NEXT_PRIVATE_API_HOST=https://api.meltingmomentscakes.com
   NEXT_PUBLIC_GOOGLE_MAPS_API_KEY=<the storefront's browser Maps key>
   NEXT_PUBLIC_GOOGLE_MAPS_MAP_ID=<the storefront's map id>
   ```
   > The two Google Maps values power the custom-order address pin (Custom
   > Orders → New). They can be the storefront's own browser key — add the
   > admin domain(s) (`admin.meltingmomentscakes.com`, the `*.vercel.app`
   > preview) to the key's HTTP-referrer restrictions, with the Maps
   > JavaScript, Places (New) and Geocoding APIs enabled. Without the key the
   > console still takes custom orders, with a typed address and no pin (so no
   > Slider/Lalamove booking). `NEXT_PUBLIC_` values are inlined at build, so a
   > change needs a redeploy.
   >
   > **Why `/api/v1` and not the full URL?** The admin app is deployed on `vercel.app` (a different eTLD+1 from `api.meltingmomentscakes.com`). Browsers block `SameSite=Lax` cookies on cross-site JS fetch calls, so every API call after login would return 401. Using a relative path routes requests through the built-in Next.js proxy (`next.config.ts`), keeping cookies same-origin. Once you add the custom domain `admin.meltingmomentscakes.com` (same site as the API), you may switch to the absolute URL if desired.
4. Click **Deploy** and verify the preview URL
5. Go to **Settings → Domains** → add `admin.meltingmomentscakes.com`

---

## Step 11b: Google Cloud Storage (Media Storage)

GCS stores product images and other uploaded assets. Authentication is via
Application Default Credentials — the GCE VM's default service account — so
there are no access-key/secret pairs to manage; the two settings below are just
bucket names.

### Buckets

Two buckets are used:

- **`mm-product-images`** — public-read, serves product images at
  `https://storage.googleapis.com/mm-product-images/<key>`. Configured in
  `GCS_IMAGE_BUCKET`.
- **`melting-moments-data`** — private (uniform bucket-level access,
  public-access-prevention), holds settlement invoices under the `invoices/`
  prefix and other finance/data documents. Configured in `GCS_INVOICE_BUCKET`.
  Downloads are served through short-lived V4 signed URLs.

### Service account access

The API runs on the GCE VM under its default compute service account. No key
file is deployed — `storage.Client()` picks up the VM identity from the metadata
server. The instance has the `cloud-platform` scope, so IAM alone decides what it
can do, and since 2026-11-11 IAM is least-privilege — exactly the permissions
the IAM recommender saw it use over 90 days:

| Grant | Where | Why |
|---|---|---|
| `roles/logging.logWriter` | project | Docker's `gcplogs` driver |
| `roles/serviceusage.serviceUsageConsumer` | project | client libraries bill API calls to the project |
| `roles/storage.objectUser` + `roles/storage.bucketViewer` | each of `mm-product-images`, `melting-moments-data`, `melting-moments-cakes-backups` | uploads, deletes, backups and their pruning |
| `roles/iam.serviceAccountTokenCreator` | on the service account itself | IAM-signs V4 URLs for the private bucket |

It used to hold `roles/editor`, so a compromised VM could delete any bucket,
every backup and the VM itself. If the VM ever needs a new Google API, grant
that one role — do not restore Editor. Rollback, if something breaks:
`gcloud projects add-iam-policy-binding melting-moments-cakes --member=serviceAccount:136865397988-compute@developer.gserviceaccount.com --role=roles/editor`.

Cloud Storage Data Access audit logs (`ADMIN_READ`, `DATA_READ`, `DATA_WRITE`)
are on for the project, so every read of an employee document or backup is
attributable. Anonymous reads of the public image bucket are not logged.

### Summary of values for Step 13c

| Setting | Value |
|--------|-------|
| `GCS_IMAGE_BUCKET` | `mm-product-images` (public-read product images) |
| `GCS_INVOICE_BUCKET` | `melting-moments-data` (private invoices/data) |
| `GOOGLE_GEOCODING_BILLING_PROJECT` | Maps-billing GCP project ID (optional; uses VM service-account OAuth) |
| `GOOGLE_GEOCODING_TIMEOUT_SECONDS` | `5.0` |

---

## Step 11c: Sentry Error Monitoring

Sentry captures unhandled exceptions, React render errors, App Router request errors, source maps, and FastAPI 500s. Use separate Sentry projects so storefront, admin, and API issues stay separated.

### Create Sentry projects

Create these projects in the same Sentry org:

| Runtime | Sentry project slug | Platform |
|---|---|---|
| Storefront frontend | `mm-frontend` | Next.js |
| Admin frontend | `mm-admin` | Next.js |
| Ecommerce API | `mm-backend` | Python / FastAPI |

For each project, copy the DSN from **Project Settings → Client Keys (DSN)**.

### Create a Sentry auth token

This token is only for source-map upload during Vercel builds.

1. Go to Sentry → **Settings → Auth Tokens → Create New Token**
2. Grant `project:releases` and `org:read`
3. Add the token as `SENTRY_AUTH_TOKEN` in each Vercel project

### Vercel env — storefront

Add these in Vercel → storefront project → **Settings → Environment Variables**:

| Variable | Value |
|---|---|
| `NEXT_PUBLIC_SENTRY_DSN` | DSN from `mm-frontend` |
| `NEXT_PUBLIC_APP_ENV` | `production` |
| `NEXT_PUBLIC_SENTRY_TRACES_SAMPLE_RATE` | `0.02` |
| `NEXT_PUBLIC_SENTRY_REPLAYS_SESSION_SAMPLE_RATE` | `0` |
| `SENTRY_AUTH_TOKEN` | Sentry auth token |
| `SENTRY_ORG` | Sentry org slug |
| `SENTRY_PROJECT` | `mm-frontend` |

### Vercel env — admin

Add these in Vercel → admin project:

| Variable | Value |
|---|---|
| `NEXT_PUBLIC_SENTRY_DSN` | DSN from `mm-admin` |
| `NEXT_PUBLIC_APP_ENV` | `production` |
| `NEXT_PUBLIC_SENTRY_TRACES_SAMPLE_RATE` | `0.02` |
| `NEXT_PUBLIC_SENTRY_REPLAYS_SESSION_SAMPLE_RATE` | `0` |
| `SENTRY_AUTH_TOKEN` | Sentry auth token |
| `SENTRY_ORG` | Sentry org slug |
| `SENTRY_PROJECT` | `mm-admin` |

### GitHub secret — ecommerce API

Add this to GitHub → `hussu97/mm-ecommerce` → **Settings → Environments → production → Secrets**:

| Secret | Value |
|---|---|
| `SENTRY_DSN` | DSN from `mm-backend` |

The deploy workflow writes `SENTRY_DSN` and `SENTRY_ENVIRONMENT=production` into `/opt/melting-moments-cakes/.env`, and `docker-compose.prod.yml` passes them into the API container.
The API defaults to `SENTRY_TRACES_SAMPLE_RATE=0.02` in production; add that secret only if you want to override the free-tier-friendly default.

### How it works

**Next.js apps**
- `instrumentation-client.ts` initializes browser Sentry and exports `onRouterTransitionStart`.
- `instrumentation.ts` registers Node/Edge Sentry and exports `onRequestError`.
- `app/error.tsx` and `app/global-error.tsx` capture React render errors.
- `next.config.ts` wraps with `withSentryConfig` only when Sentry env exists; source-map upload is enabled only when `SENTRY_AUTH_TOKEN` is present.

**FastAPI API**
- `sentry_sdk.init()` runs before app creation in `apps/api/app/main.py`.
- The custom 500 handler explicitly calls `sentry_sdk.capture_exception()` so JSON 500 responses are still reported.
- PII is disabled with `send_default_pii=False`.

### Verification

After deploying, trigger an authenticated backend smoke test:

```bash
curl -X POST https://api.meltingmomentscakes.com/api/v1/sentry-debug \
  -H "Authorization: Bearer <admin-access-token>"
```

Expected: HTTP 500, followed by a new issue in Sentry project `mm-backend`.

Check **Sentry → Issues** for your organisation — the event should appear within a few seconds.

---

## Step 12: DNS Configuration

Add these records at **Namecheap → Domain List → Manage → Advanced DNS**:

| Type | Name | Value | Notes |
|------|------|-------|-------|
| A | `@` | GCP VM external IP | Web storefront root (apex) |
| CNAME | `www` | `cname.vercel-dns.com` | Vercel redirect |
| CNAME | `admin` | `cname.vercel-dns.com` | Admin panel |
| A | `api` | GCP VM external IP | FastAPI backend |

> **Vercel custom domains**: After adding a custom domain in Vercel, it will show you the exact DNS record needed (either A or CNAME depending on apex vs subdomain). Follow those instructions; the values above are typical.

> **Namecheap tip**: CNAME records for the apex domain (`@`) are not supported — use the A record for `@` pointing to the VM IP instead. For `www`, Namecheap supports CNAME fine.

---

## Step 13: SSH Key Setup + GitHub Actions Secrets

### 13a: Generate a dedicated deploy key

Run this **locally** (not on the VM). Do not use your personal SSH key.

```bash
ssh-keygen -t ed25519 -C "mm-deploy-key" -f ~/.ssh/mm_deploy_key -N ""
```

This creates two files:
- `~/.ssh/mm_deploy_key` — **private key** (goes into GitHub secrets)
- `~/.ssh/mm_deploy_key.pub` — **public key** (goes into GCP metadata)

### 13b: Add the public key to GCP VM metadata

> **Important:** Do NOT manually edit `~/.ssh/authorized_keys` on the VM. GCP's guest agent periodically overwrites that file from instance metadata, removing any keys you added by hand. The only persistent way to add SSH keys is via GCP metadata.

```bash
# Get your VM username (the short name before the @ in your gcloud SSH prompt)
gcloud compute ssh mm-backend --project=melting-moments-cakes --zone=me-central1-a --command="whoami"
# e.g. output: hussain

# Add the public key to the instance metadata (replace USERNAME with the output above)
gcloud compute instances add-metadata mm-backend \
  --project=melting-moments-cakes \
  --zone=me-central1-a \
  --metadata ssh-keys="USERNAME:$(cat ~/.ssh/mm_deploy_key.pub)"
```

Verify it works:
```bash
ssh -i ~/.ssh/mm_deploy_key USERNAME@$(gcloud compute instances describe mm-backend \
  --project=melting-moments-cakes --zone=me-central1-a \
  --format="get(networkInterfaces[0].accessConfigs[0].natIP)")
```

### 13c: Add secrets to GitHub Actions

In GitHub → repo → **Settings → Secrets and variables → Actions → Environments → production**, add every secret in the table below.

The `deploy.yml` workflow SSHes into the GCP VM on every push to `main`, writes the `.env` file from these secrets, runs migrations, and restarts the API. Vercel handles web + admin deployments automatically via its GitHub integration.

#### SSH connection

| Secret | Value | How to get it |
|--------|-------|---------------|
| `SERVER_HOST` | GCP VM external IP | `gcloud compute instances describe mm-backend --project=melting-moments-cakes --zone=me-central1-a --format="get(networkInterfaces[0].accessConfigs[0].natIP)"` |
| `SERVER_USER` | VM username | `gcloud compute ssh mm-backend --zone=me-central1-a --command="whoami"` |
| `SERVER_SSH_KEY` | Private key contents | `cat ~/.ssh/mm_deploy_key` |

#### App

| Secret | Production value | Notes |
|--------|-----------------|-------|
| `APP_ENV` | `production` | Literal |
| `USE_SSL` | `true` | Set to `false` until SSL certs are issued (Step 7) |

#### Database

| Secret | Production value | Notes |
|--------|-----------------|-------|
| `POSTGRES_USER` | e.g. `mm_user` | Choose your own — must match `DATABASE_URL` |
| `POSTGRES_PASSWORD` | strong password | Choose your own — must match `DATABASE_URL` |
| `POSTGRES_DB` | `mm_ecommerce` | Choose your own — must match `DATABASE_URL` |
| `DATABASE_URL` | `postgresql+asyncpg://<user>:<password>@postgres:5432/<db>` | Use `postgres` (container hostname), not `localhost` |
| `DATABASE_POOL_SIZE` | `5` | SQLAlchemy baseline. Compose passes 5 to storefront `api` / `api-green` and **hardcodes 2** on `pos-api` / `pos-api-green` so a secret here cannot enlarge the register's idle pool |
| `DATABASE_MAX_OVERFLOW` | `8` | Burst above the pool. Compose passes 8 to the storefront and **hardcodes 3** on the register |
| `REDIS_URL` | `redis://redis:6379/0` | Use `redis` (container hostname), not `localhost` |

#### Security

| Secret | Production value | Notes |
|--------|-----------------|-------|
| `SECRET_KEY` | 64-char hex string | `openssl rand -hex 32` |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | `30` | Literal |
| `REFRESH_TOKEN_EXPIRE_DAYS` | `30` | Literal |
| `PASSWORD_RESET_EXPIRE_MINUTES` | `60` | Literal |

#### CORS & allowed hosts

| Secret | Production value | Notes |
|--------|-----------------|-------|
| `CORS_ORIGINS` | `["https://meltingmomentscakes.com","https://admin.meltingmomentscakes.com"]` | JSON array, no spaces |
| `ALLOWED_HOSTS` | `["api.meltingmomentscakes.com"]` | JSON array, no spaces |
| `POS_CORS_ORIGINS` | *(leave empty)* | Only needed for a browser-based terminal — a native iPad sends no Origin |

`POS_ALLOWED_HOSTS` is **not** a secret and is written directly by the deploy
workflow. It is kept apart from `ALLOWED_HOSTS` so the storefront's host list
and the register's cannot drift into one another.

#### pos.meltingmomentscakes.com

**Live since 26 July 2026.** The register runs as its own application
(`app.pos_main`) in its own container, carrying only what a till needs, and
`POS_REQUIRE_POS_HOST=true` means the storefront API refuses device tokens
outright. The steps below are kept for rebuilding the host from scratch.

1. **DNS** — add an `A` record for `pos.meltingmomentscakes.com` pointing at the
   VM's external IP, at the same registrar that serves the other records.
2. **Certificate** — once DNS resolves, issue one:
   ```
   docker compose -f docker-compose.prod.yml run --rm --entrypoint sh certbot -c \
     "certbot certonly --webroot -w /var/www/certbot -d pos.meltingmomentscakes.com \
      --non-interactive --agree-tos -m orders@meltingmomentscakes.com"
   ```
   nginx notices the new certificate by itself within five minutes and starts
   serving the host — no deploy needed. Its server block is deliberately absent
   until the certificate exists, because nginx refuses to start when a
   configured certificate file is missing and that would take the storefront
   API down with it.
3. **Cut the terminals over** — point each iPad at
   `https://pos.meltingmomentscakes.com/api/v1`, then set
   `POS_REQUIRE_POS_HOST=true` so the storefront API stops accepting device
   tokens altogether. Until that flag is set the old host still works and logs
   a warning on every such request, so you can watch the log go quiet before
   flipping it — which is how this cutover was done.

#### Stripe

| Secret | Production value | Notes |
|--------|-----------------|-------|
| `STRIPE_SECRET_KEY` | `sk_live_...` | Stripe dashboard → Developers → API keys |
| `STRIPE_PUBLISHABLE_KEY` | `pk_live_...` | Stripe dashboard → Developers → API keys |
| `STRIPE_WEBHOOK_SECRET` | `whsec_...` | Stripe dashboard → Developers → Webhooks → signing secret |

#### Ziina (second card gateway — **not live**)

Ziina is built, wired and switched off. It exists so that a Stripe incident can
be answered by flipping a row in **Admin → Payment Gateways** instead of cutting
a release. Leaving every secret below unset is the supported production state:
the gateway row ships inactive, `ZIINA_ENABLED` defaults false in three separate
files, and the admin refuses to activate a gateway that has no credentials — so
the toggle is visible on production and cannot do anything.

| Secret | Production value | Notes |
|--------|-----------------|-------|
| `ZIINA_ENABLED` | `false` | The master switch. Leave false until Ziina is signed off. |
| `ZIINA_API_KEY` | *(unset)* | Ziina dashboard → Developers → API keys |
| `ZIINA_WEBHOOK_SECRET` | *(unset)* | Your own value — set it and the URL together via `POST /webhook` |
| `ZIINA_API_URL` | *(unset)* | Defaults to `https://api-v2.ziina.com/api` |
| `ZIINA_TEST_MODE` | *(unset)* | `true` sends `test: true` on every intent — sandbox only |
| `ZIINA_TIMEOUT_SECONDS` | *(unset)* | Defaults to `10` |

**To go live on Ziina later**, in this order: set `ZIINA_API_KEY` and
`ZIINA_WEBHOOK_SECRET`, set `ZIINA_ENABLED=true`, deploy (the API refuses to
boot if the flag is on and either secret is missing), register the webhook at
`https://api.meltingmomentscakes.com/api/v1/webhooks/ziina`, then activate the
row in the admin. To make Ziina the *primary*, give it a lower priority number
than Stripe; to keep it purely as a standby, leave the priorities alone and it
will only be reached when Stripe cannot produce a session.

#### Paymob (third card gateway — **not live**)

Paymob is built, wired and switched off, for the same reason Ziina is: a Stripe
incident should be a row flip in **Admin → Payment Gateways**, not a release.
It also carries Apple Pay through its own integration. Leaving every secret
below unset is the supported production state: the gateway row ships inactive
(migration `291`), `PAYMOB_ENABLED` defaults false in three separate files, and
the provider reports itself unconfigured unless every credential the money path
needs is present — so the toggle is visible on production and cannot do
anything.

| Secret | Production value | Notes |
|--------|-----------------|-------|
| `PAYMOB_ENABLED` | `false` | The master switch. Leave false until Paymob is signed off. |
| `PAYMOB_ALLOWED_EMAILS` | *(unset)* | Staged rollout. Comma-separated account emails; when set, only those signed-in (non-guest) accounts are offered Paymob — ahead of every other gateway, whatever the priorities — and everyone else skips it. Webhooks and the reconcile sweep are unaffected. Clear it to open Paymob to all. |
| `PAYMOB_SECRET_KEY` | *(unset)* | Paymob dashboard → Settings → Account info. Sent as `Authorization: Token …` for intentions and refunds |
| `PAYMOB_PUBLIC_KEY` | *(unset)* | Same page. Public; rides on the hosted checkout URL |
| `PAYMOB_API_KEY` | *(unset)* | Same page. Minted into the Bearer token the transaction reads (inquiry, refund read-back) need — not the secret key |
| `PAYMOB_HMAC_SECRET` | *(unset)* | Same page. Verifies `?hmac=` on every callback and on the customer's return redirect |
| `PAYMOB_CARD_INTEGRATION_ID` | *(unset)* | Dashboard → Developers → Payment integrations. **Live** id in production — test and live ids differ, and a callback from an id not configured here is ignored |
| `PAYMOB_APPLE_PAY_INTEGRATION_ID` | *(unset)* | Optional. Unset (`0`) means no Apple Pay through Paymob |
| `PAYMOB_CALLBACK_BASE_URL` | *(unset)* | `https://api.meltingmomentscakes.com` — each intention's `notification_url` and `redirection_url` are built from it |
| `PAYMOB_API_URL` | *(unset)* | Defaults to `https://uae.paymob.com` |
| `PAYMOB_CHECKOUT_URL` | *(unset)* | Defaults to `https://uae.paymob.com/unifiedcheckout` (the documented form; it redirects to `uae.checkout.paymob.com`) |
| `PAYMOB_TIMEOUT_SECONDS` | *(unset)* | Defaults to `10` |
| `PAYMOB_CHECKOUT_EXPIRY_SECONDS` | *(unset)* | Defaults to `86400` (24h, like Stripe's session; inside the 48h stale-checkout sweep) |

There is no webhook to register in the Paymob dashboard: every intention names
its own callback. They land at
`https://api.meltingmomentscakes.com/api/v1/payments/webhooks/paymob`, and the
customer's browser returns through
`https://api.meltingmomentscakes.com/api/v1/payments/paymob/return`.

**To go live on Paymob later**, in this order: work through the sandbox
checklist below, set the six required secrets (`PAYMOB_SECRET_KEY`,
`PAYMOB_PUBLIC_KEY`, `PAYMOB_API_KEY`, `PAYMOB_HMAC_SECRET`,
`PAYMOB_CARD_INTEGRATION_ID`, `PAYMOB_CALLBACK_BASE_URL`), set
`PAYMOB_ENABLED=true`, deploy (the API refuses to boot if the flag is on and any
of the six is missing), set Paymob's real `fee_percent` / `fee_fixed` on its
`payment_gateways` row, then activate the row in the admin. Priorities work as
they do for Ziina: a lower number than Stripe makes Paymob the primary; leaving
them alone keeps it as a standby reached only when the gateways ahead of it
cannot produce a session.

**Testing on production first.** Set `PAYMOB_ALLOWED_EMAILS` to your own
account email *before* `PAYMOB_ENABLED=true`, deploy, and activate the row with
its priority untouched. Your signed-in checkouts go to Paymob; every other
customer stays on Stripe (Paymob is not even a failover target for them). The
admin will not let you deactivate the last *unrestricted* gateway while the
list is set. Apple Pay keeps following the unrestricted default (Stripe).

**Paymob go-live checklist (sandbox).** Each of these is a place the provider
was written from documentation that is silent or ambiguous. Confirm every one
against real sandbox traffic before the flag goes on:

- [ ] HMAC verifies on real callbacks — including a wallet / Apple Pay payment
      whose `source_data.*` fields are null (the docs never show one).
- [ ] `client_secret` expiry and reuse behave as `expiration` says — a page
      opened after expiry refuses to pay, and one secret cannot pay twice.
- [ ] `GET /v1/intention/element/{public_key}/{client_secret}/` exists and
      answers with `status` / `confirmed` (the abandoned-cart resume lookup
      depends on it).
- [ ] `refunded_amount_cents` on the transaction GET updates synchronously
      after a refund POST (the refund read-back relies on it).
- [ ] Multiple partial refunds on one transaction work
      (`can_process_multiple_refunds`).
- [ ] Refund/void callback shape: which object arrives — the parent with
      `is_refunded`/`is_voided`, the child with `has_parent_transaction`, or
      both. Either is handled (a child is resolved through its parent, read
      back from Paymob), but confirm, and confirm `is_refunded` is set on a
      *partial* refund too.
- [ ] The refund POST's reply: `amount_cents` is this refund's own amount
      (it is capped at the request either way), and whether a refund that is
      still `pending` already counts in the parent's `refunded_amount_cents`
      (the retry-safety read-back relies on it).
- [ ] Transaction inquiry by Paymob order id returns the *latest* transaction
      when an order has several (decline then paid retry), and answers a 4xx
      (not an empty 200) for an order with no transaction — both read as
      "no payment" here.
- [ ] Put one real sandbox callback **and** one real redirect of each kind —
      card success, card decline, Apple Pay, refund, void — through
      `paymob_provider.parse_webhook` / `parse_return`. The signed-field shape
      check (`_assert_signed_shape`) rejects anything not in Paymob's
      documented shape (e.g. `12500.0`, lowercase currency, null flags); a
      rejected success is still recovered by the reconcile sweep, but a
      rejected decline or refund would not be.
- [ ] `billing_data.country` is accepted as ISO alpha-3 (`ARE`), as in
      Paymob's examples.
- [ ] A 401/403/404 creating an intention (bad key, unknown integration id)
      fails over to the next gateway — confirm Paymob does not also use those
      codes for faults in the order itself.
- [ ] Real decline `acq_response_code` values match the provisional ISO-8583
      map in `paymob_provider._ACQ_FAILURE_REASONS`.
- [ ] `notification_url` is honoured for the Apple Pay integration id, not
      only the card one.
- [ ] The canonical hosted checkout URL form
      (`{PAYMOB_CHECKOUT_URL}/?publicKey=…&clientSecret=…`) is the one Paymob
      intends merchants to use.
- [ ] Paymob's Apple Pay domain association file can be served alongside
      Stripe's Apple Pay without breaking it (see `PAYMOB_APPLE_DOMAIN_ASSOCIATION`
      in Step 10).
- [ ] Real `fee_percent` / `fee_fixed` from the signed Paymob pricing are set on
      the `payment_gateways` row (migration `291` leaves the column defaults).

#### Email (Resend)

| Secret | Production value | Notes |
|--------|-----------------|-------|
| `RESEND_API_KEY` | `re_...` | Resend dashboard → API Keys |
| `FROM_EMAIL` | `noreply@meltingmomentscakes.com` | Must match a verified Resend sending domain. Unmonitored — the emails tell customers not to reply. |

#### Google Cloud Storage (media storage)

Bucket names, not secrets — auth is via the VM service account (ADC). Both
default correctly in the workflows, so a GitHub secret is only needed to point
at a different bucket.

| Setting | Production value | Notes |
|--------|-----------------|-------|
| `GCS_IMAGE_BUCKET` | `mm-product-images` | Public-read product images |
| `GCS_INVOICE_BUCKET` | `melting-moments-data` | Private invoices/data (signed-URL downloads) |

#### Google Maps Geocoding (marketplace address enrichment)

The API container uses Application Default Credentials from the VM's attached
service account — no API key or service-account key file is deployed. Enable
Geocoding API v4 and billing in the listed project, give that VM service account
`roles/serviceusage.serviceUsageConsumer` on it, and ensure the VM has the
`cloud-platform` access scope. This grants the minimal quota-consumer permission;
the service only requests the narrower Maps geocoding OAuth scope.

| Setting | Production value | Notes |
|--------|-----------------|-------|
| `GOOGLE_GEOCODING_BILLING_PROJECT` | GCP project ID | Used as `X-Goog-User-Project` for Maps billing and quota. Empty means missing marketplace pins stay unpinned without failing ingestion. |
| `GOOGLE_GEOCODING_TIMEOUT_SECONDS` | `5.0` | Request timeout; an upstream failure is recorded as a no-retry address result. |

#### BNPL — Tabby

| Secret | Production value | Notes |
|--------|-----------------|-------|
| `TABBY_API_KEY` | `sk_...` | Tabby merchant dashboard |
| `TABBY_PUBLIC_KEY` | `pk_...` | Tabby merchant dashboard |
| `TABBY_MERCHANT_CODE` | your code | Tabby merchant dashboard |

#### BNPL — Tamara

| Secret | Production value | Notes |
|--------|-----------------|-------|
| `TAMARA_API_KEY` | API key | Tamara merchant dashboard |
| `TAMARA_API_URL` | `https://api.tamara.co` | Literal (use `https://api-sandbox.tamara.co` for staging) |

#### Courier — Lalamove

Optional. Leave the key and secret unset and zones marked `lalamove` behave
exactly like third-party ones — same price, dispatched by hand.

| Secret | Production value | Notes |
|--------|-----------------|-------|
| `LALAMOVE_API_KEY` | `pk_prod_...` | Partner Portal → Developers, **Production** tab |
| `LALAMOVE_API_SECRET` | `sk_prod_...` | Same screen. Also signs inbound webhooks |

Which kitchen a run collects from, and the number the driver calls, are **not
settings** — they are columns on the branch (Admin → Branches). A zone names its
own branch; anything without a zone uses the first active branch flagged
"receives online orders" that has coordinates and a phone. A branch with no
phone number cannot be a pickup point, and the API log says so by reference.

These three are the only ones worth setting by hand. The rest are written to
`.env` with a literal fallback in the deploy workflow, so leaving them unset
gives the intended value rather than an empty one:

| Secret | Falls back to | Notes |
|--------|---------------|-------|
| `LALAMOVE_ENV` | `production` | Sandbox has no working AE pricing engine and an unfunded wallet |
| `LALAMOVE_MARKET` | `AE` | |
| `LALAMOVE_LANGUAGE` | `en_AE` | Lalamove validates this to exactly this string for the UAE |
| `LALAMOVE_SERVICE_TYPE` | `CAR` | Default vehicle. Orders from bike zones ask for Lalamove's bike first and use this if there is none |
| `LALAMOVE_SPECIAL_REQUESTS` | *(empty)* | Was `DOOR_TO_DOOR` until Aug 2026, a flat +5 AED per order for a promise drivers keep anyway |
| `LALAMOVE_WEBHOOK_PATH` | `/api/v1/webhooks/lalamove` | Must match the Partner Portal URL byte for byte — it is part of the signature |
| `LALAMOVE_TIMEOUT_SECONDS` | `8` | |
| `LALAMOVE_QUOTE_CACHE_SECONDS` | `120` | |
| `STOREFRONT_SCHEDULER_ENABLED` | `true` | The in-process loop that dispatches orders, lands arrivals, tracks drivers and sends the daily email. Storefront only |
| `DAILY_SALES_EMAIL_ENABLED` | `false` | Auto-send of the once-a-day sales report email. Off in production; set to `true` to resume. Manual send is unaffected. Storefront only |
| `VAT_LEDGER_REFRESH_ENABLED` | `true` | Rebuilds the derived VAT report cache (`vat_ledger_entries`) hourly, plus a one-time full backfill when empty. Storefront only; `false` freezes the report at its last values |
| `VAT_LEDGER_WINDOW_DAYS` | `45` | Trailing days each VAT refresh tick recomputes, so a late-settling marketplace fee is absorbed once it lands |
| `ABANDONED_CART_EMAIL_ENABLED` | `true` | Abandoned-cart recovery email: reminds, once, a customer with a real email (account or typed at checkout) who left an unpaid order or a basket they never checked out. Links to the gateway's still-live payment page when there is one, otherwise the storefront checkout. One reminder per address per 24h; nothing abandoned before 2026-09-27. Storefront only; `false` disables the loop |
| `ABANDONED_CART_AFTER_MINUTES` | `120` | How long after the last basket add (or the unpaid order being written) to wait before the reminder |
| `ABANDONED_CART_MAX_AGE_HOURS` | `23` | Don't remind orders older than this — the gateway session has usually expired (Stripe dies at ~24h), so the link would be dead |
| `ABANDONED_CART_SWEEP_MINUTES` | `15` | How often the sweep runs. `0` disables it |

**The fallbacks are load-bearing, not tidiness.** An unset secret expands to an
empty string, and an empty value in `.env` overrides the Python default rather
than deferring to it — an empty `LALAMOVE_TIMEOUT_SECONDS` fails float parsing
and the API does not boot. The two credentials are deliberately *not*
defaulted: empty there means "no courier", which the code is built to handle.

Setting the two credentials:

```bash
gh secret set LALAMOVE_API_KEY --repo hussu97/mm-ecommerce
gh secret set LALAMOVE_API_SECRET --repo hussu97/mm-ecommerce
```

Two things have to be done in the Partner Portal, not here:

1. **Webhook URL** → `https://api.meltingmomentscakes.com/api/v1/webhooks/lalamove`,
   Webhook Version 3. The path is part of what the signature covers, so it must
   match `LALAMOVE_WEBHOOK_PATH` byte for byte. An endpoint that fails to answer
   200 ten times in a day is disabled by Lalamove, after which no order gets a
   status until someone re-enters the URL.
2. **Fund the wallet.** Orders debit it the moment they are placed; an empty
   wallet fails dispatch with `ERR_INSUFFICIENT_CREDIT`. The failure is recorded
   on the order and surfaced in the admin, and the order can be re-dispatched
   once topped up — but nothing is collected in the meantime.

#### Cloudflare Turnstile — the bot check on signup

Two endpoints make us send mail to an address the caller typed: `/auth/register`
and `/auth/forgot-password`. Between April and August a bot used both to send a
welcome and a reset — seven to eighty seconds apart — to eighteen harvested
addresses. Rate limiting was already in place and irrelevant: `5/minute` per IP
stops a burst, and this was one signup every few hours from somewhere new. The
cost is not to us directly but to the people receiving unsolicited mail from our
domain, and to the sending reputation that eventually gets throttled for it.

Set it up at **dash.cloudflare.com → Turnstile → Add site**, domain
`meltingmomentscakes.com`, widget mode **Managed** (invisible to almost
everyone). It is free and needs no Cloudflare plan.

| Where | Key | Notes |
|-------|-----|-------|
| GitHub secret, `mm-ecommerce` | `FIREBASE_PROJECT_ID` | `melting-moments-cakes`. Not secret, but it is the audience check. `gh secret set FIREBASE_PROJECT_ID --repo hussu97/mm-ecommerce` |
| Vercel env, storefront | `NEXT_PUBLIC_FIREBASE_API_KEY` | `AIzaSyC38DuQCuPjs-jK04f1YQF4wQdoCBAvPxE`. Public by design; restricted by HTTP referrer and to an SMS region allowlist: AE, SA, OM, BH, KW, QA, IN, PK, AU, GB, US (Firebase console → Authentication → Settings → SMS region policy). |
| Vercel env, storefront | `NEXT_PUBLIC_FIREBASE_AUTH_DOMAIN` | `melting-moments-cakes.firebaseapp.com` |
| Vercel env, storefront | `NEXT_PUBLIC_FIREBASE_PROJECT_ID` | `melting-moments-cakes` |
| Vercel env, storefront | `NEXT_PUBLIC_FIREBASE_APP_ID` | `1:136865397988:web:9012ddfa2418fb8ac280f1` |
| GitHub secret, `mm-ecommerce` | `TURNSTILE_SECRET_KEY` | The private half. `gh secret set TURNSTILE_SECRET_KEY --repo hussu97/mm-ecommerce` |
| Vercel, **web** project | `NEXT_PUBLIC_TURNSTILE_SITE_KEY` | The widget half. Public by design — it identifies the site, it authorises nothing |

**Both halves, or neither.** Empty disables the check at both ends: the
storefront renders no widget and the API asks for no token. That is deliberate —
shipping the code before the keys exist must not lock real customers out of
signing up. It also means setting only the secret would refuse every signup,
because no page would be producing a token. Set the Vercel variable first, then
the GitHub secret, then redeploy.

Cloudflare's test keys are worth knowing: site `1x00000000000000000000AA` with
secret `1x0000000000000000000000000000000AA` always passes, and
`2x0000000000000000000000000000000AA` always fails. The secrets are answered
locally without touching the network, so a test suite exercises the wired-up
path without one.

A signed-in customer asking for a reset link to **their own** address is not
challenged — they hold a session for that mailbox, which proves more than a
widget could, and the account settings screen has no widget on it.

If Cloudflare is unreachable the request goes through and the log says so. Their
outage should not become ours.

#### Storefront on-demand purge (`revalidateTag`)

After a committed write to anything the storefront caches — the catalogue,
per-branch stock, busy mode, the delivery map, a promo code, CMS, blog,
translations — the API POSTs the affected cache tags to the storefront's
`/api/revalidate` route (`app/services/storefront_cache.py`), and a 30-second
sweep does the same when a timed stockout or a coupon window lapses. With the
purge in place the storefront holds that content for 10 minutes instead of 1.

| Where | Key | Notes |
|-------|-----|-------|
| GitHub secret, `mm-ecommerce` | `STOREFRONT_REVALIDATE_URL` | `https://meltingmomentscakes.com/api/revalidate` |
| GitHub secret, `mm-ecommerce` | `STOREFRONT_REVALIDATE_SECRET` | `openssl rand -hex 32`. Reaches `api` **and** `pos-api` (the till toggles stock and busy mode) |
| Vercel, **web** project (Production) | `STOREFRONT_REVALIDATE_SECRET` | The same value. Server-only — never `NEXT_PUBLIC_` |

**Order matters.** The web lengthens its TTL only when it has the secret, and
nothing purges it until the API does. So: set both GitHub secrets, deploy the
API (a secret does nothing until the deploy rewrites `.env`), confirm a purge in
the API log (`storefront purge ok`), and only then add the Vercel variable and
redeploy the web. Empty on either side is today's 60-second behaviour.

#### Courier — noon Send (Rider-on-Demand)

Optional, and safe to leave unset: a `noon_send` zone with no credentials simply
dispatches through Lalamove. Same for anything noon Send refuses — past their
distance cap, outside the fleet area, or nobody free — so this can never strand
an order.

Only the `Sharjah Central` zone uses it. noon Send cannot cross an emirate
boundary and the kitchen is in Sharjah, so Ajman and Dubai are not candidates
however the map is redrawn.

> **Read this before deploying.** **Every** order in a `noon_send` zone now goes
> to noon Send. There is no allow-list and no trial account — the polygon is the
> whole decision, and anything noon Send refuses falls back to Lalamove
> automatically.
>
> That makes `NOON_SEND_ENV` the only thing between a customer's cake and a real
> rider, so **it and `NOON_SEND_API_KEY` must name the same fleet**. A `staging`
> task is created, tracked and cancelled for real and is collected by nobody —
> which was survivable when one known account was routed there and is not
> survivable now. Both default to production; set them together or not at all.
| `NOON_SEND_WEBHOOK_API_KEY` | a secret you generate | Hand the same value to the integrations team with the webhook URLs |
| `MAPBOX_ACCESS_TOKEN` | a `pk.` token from account.mapbox.com | **Optional.** Drives "driver 6 min · 4.2 km away" on the register and the admin. Empty falls back to a straight-line estimate with no ETA — nothing breaks. Directions needs no scope, so leave every secret scope unticked; and leave the URL restriction **empty**, because Mapbox enforces it on the `Referer` header that a server request does not send. |
| `NOON_SEND_ENFORCE_WEBHOOK_KEY` | `false` | Whether a push missing that key is refused. Leave off until the key noon actually sends matches the one above — compare the two fingerprints on any `webhook_logs` row. Enforcing before they agree discards live delivery updates, which is what happened during the trial. |

The rest fall back in the deploy workflow:

| Secret | Falls back to | Notes |
|--------|---------------|-------|
| `NOON_SEND_ENV` | `production` | The fleet a task is created against. `staging` creates real tasks that no rider collects — see the note above |
| `NOON_SEND_LOCALE` | `en-ae` | |
| `NOON_SEND_CLIENT_CODE` | `noon_food` | `noon_food` or `nownow` |
| `NOON_SEND_MAX_DISTANCE_M` | `20000` | Matches the 20 km the rate card prices to and the radius `Sharjah Central` is drawn at. Never set it tighter than the zone — see the note above. `GET /public/v1/configurations` reports the real per-partner limit |
| `NOON_SEND_DETOUR_FACTOR` | `1.49` | Straight line to road distance. Only used to estimate cost — there is no quotation API |
| `NOON_SEND_BASE` | `12` | **A fare in dirhams, not a URL.** The bike rate off the published card, and the reason this courier is worth having — on a bike they beat Lalamove at every distance in range |
| `NOON_SEND_BULKY_BASE` | `25` | The car tier, in dirhams. Standard cakes go by bike, so this is the exception price |
| `NOON_SEND_SURGE_AED` | `1` | Added across all bands during 12:00–15:00 and 19:00–22:00 Dubai time |
| `NOON_SEND_SMS_AED` | `0.5` | Flat per-order SMS fee noon Send bills **us** on top of carriage. Folded into our courier cost for the live noon-vs-Slider-bike routing decision and the margin figure; never a customer charge |
| `NOON_SEND_TIMEOUT_SECONDS` | `8` | |

```bash
gh secret set NOON_SEND_API_KEY --repo hussu97/mm-ecommerce
gh secret set NOON_SEND_WEBHOOK_API_KEY --repo hussu97/mm-ecommerce
gh secret set MAPBOX_ACCESS_TOKEN --repo hussu97/mm-ecommerce
```

#### GrubOps (aggregator out-of-stock sync)

Mirrors "mark out of stock" from the register onto Noon, Talabat and Deliveroo,
so the shop says it once instead of twice. One way only — this app is the source
of truth and GrubOps is told.

GrubTech publish no partner API, so the integration signs in as a console user
against their Cognito pool. `GRUBOPS_PASSWORD` is a real password: it goes in
secrets, never in the repo, and rotating it in the GrubOps console means setting
it here and redeploying.

> **Leave `GRUBOPS_SYNC_ENABLED` false until the item map is seeded and
> approved.** The map is built by matching item names, which is a guess until a
> human confirms it in the admin console (Integrations → GrubOps). Turning the
> sync on with a half-built map takes the wrong things off the aggregators.
> Nothing is ever pushed for an unapproved row, so shipping it off and seeding
> at leisure is safe.

| Secret | Falls back to | Notes |
|--------|---------------|-------|
| `GRUBOPS_SYNC_ENABLED` | `false` | The kill switch. Off until the map is approved |
| `GRUBOPS_USERNAME` | — | The GrubOps console login |
| `GRUBOPS_PASSWORD` | — | That login's password |
| `GRUBOPS_PARTNER_ID` | `6922fe267f5b1c6d208c634f` | This account's partner id |
| `GRUBOPS_COGNITO_CLIENT_ID` | `75n3em3l16kvhnf6c512680vm9` | GrubOps 2.0 **console** app client; force-complete authorises on the token aud, so the integration client `2d8lmtmc…` 403s and only this one works |
| `GRUBOPS_COGNITO_REGION` | `eu-west-2` | |
| `GRUBOPS_API_BASE` | `https://internal-api.grubtech.io` | Availability writes |
| `GRUBOPS_CATALOG_API_BASE` | `https://api-grubone.grubtech.io` | Brands and menu listing — a different host, which is their split |
| `GRUBOPS_SOURCE` | `grubOps 2.0` | Stamped on every record we write, and deliberately the same string their own console stamps. Leave it alone |
| `GRUBOPS_TIMEOUT_SECONDS` | `8` | |
| `GRUBOPS_RECONCILE_TICK_SECONDS` | `120` | How often the loop recomputes and pushes differences |
| `PORTAL_AVAILABILITY_RECONCILE_ENABLED` | `false` | Runs the direct-portal availability loop for non-Foodics branches (DSO): reads Careem / noon / Keeta each tick and logs the plan against MM's availability. Writes nothing on its own |
| `PORTAL_AVAILABILITY_LIVE_CHANNELS` | *(empty)* | Comma list of channels allowed to write (`careem,noon,keeta`; add `careem:options` for Careem sizes (verified live 2026-12-16)). Empty = dry run |
| `PORTAL_AVAILABILITY_DIRECTION` | `both` | `off_only` takes things off sale but never puts them back on |
| `PORTAL_AVAILABILITY_RECONCILE_TICK_SECONDS` | `600` | How often the loop reads the portals (Careem has no bulk read) |
| `GRUBOPS_ORDERS_ENABLED` | `false` | Aggregator order ingest kill switch. Off until watched once in prod |
| `GRUBOPS_ORDERS_API_BASE` | `https://api-grubops.grubtech.io` | The console host orders answer on |
| `GRUBOPS_ORDERS_TICK_SECONDS` | `60` | How often the ingest loop polls GrubOps for orders |
| `AGG_AUTO_CLOSE_SECONDS` | `300` | How long a packed aggregator order waits before auto-closing to delivered (no signal comes after the Foodics dispatch) |
| `FOODICS_ORDER_PUSH_ENABLED` | `false` | Drive aggregator orders forward on Foodics (dispatch/finalise/cancel) instead of GrubOps force-*. Off until watched once in prod |
| `FOODICS_CONSOLE_BASE` | `https://console.foodics.com` | Foodics **console** base — this is the console integration, not the developer API |
| `FOODICS_ACCOUNT_NUMBER` | `862261` | Business/account reference the console signs in with |
| `FOODICS_EMAIL` | (unset) | Console owner email |
| `FOODICS_PASSWORD` | (unset) | Console owner password — the provider logs in with it to derive the session. GitHub secret |
| `FOODICS_TIMEOUT_SECONDS` | `8` | Foodics HTTP timeout |
| `AGGREGATOR_INGEST_ENABLED` | `true` | The one aggregator switch: the daily sales/finance sweep, reconciliation, **and** order promotion (scraped orders → real MM orders for every branch — product-mapped and stock-affecting, but never touching the POS). Storefront only |
| `AGGREGATOR_CONFIG_ENCRYPTION_KEY` | (unset) | Fernet key encrypting the derived session blobs at rest in `aggregator_session`. Empty keeps the ingest inert rather than storing credentials in plaintext. `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`. GitHub secret |
| `AGGREGATOR_SESSION_PUSH_TOKEN` | (unset) | Bearer the bootstrap/warmer worker presents to `POST /aggregators/session` — the one write path into `aggregator_session`. GitHub secret |
| `TWOCAPTCHA_API_KEY` | (unset) | Optional 2captcha key for Careem reCAPTCHA v2 image grids on **aggregator-worker** (not the API). Empty: the worker still attempts the audio challenge. GitHub secret |
| `AGGREGATOR_RUN_HOUR_DXB` | `23` | Hour (Asia/Dubai) of the once-daily pass that mirrors sales + finance and reconciles every aggregator. Wall-clock anchored with a boot catch-up so a redeploy never skips a run |
| `AGGREGATOR_LOOKBACK_DAYS` | `1` | The sales lookback window for the daily pass. 1 day for now; widen as we scale |
| `AGGREGATOR_PROMOTE_LOOKBACK_DAYS` | `30` | How far back promotion reaches — separate from the sales lookback. Statements settle days-to-weeks late and a statement line only links to its MM order once promoted, so promotion must cover the settlement window or the payout→statement→line→order→mm chain never closes |
| `AGGREGATOR_GRUBOPS_ADOPT_GRACE_HOURS` | `12` | On a GrubOps branch, promotion defers rather than filing a standalone (which would duplicate the GrubOps order) for this many hours; past the grace it files one as recovery |
| `AGGREGATOR_REAUTH_WAIT_SECONDS` | `360` | Trigger-based re-auth: an ingest pass that hits a dead/expired session flags it and waits this long for the worker's reauth daemon to bring it back, then retries. 0 disables the wait |
| `AGGREGATOR_REAUTH_POLL_SECONDS` | `5.0` | How often the waiting ingest pass re-checks whether the session is live again |
| `AGGREGATOR_NOON_PUBLICATION_LOOKBACK_DAYS` | `14` | Noon publishes wallet statements ~weekly; its finance discovery widens the 1-day lookback to at least one publish cycle |
| `AGGREGATOR_SALES_REFRESH_MINUTES` | `60` | The rolling sales-only refresh cadence — separate from the daily pass. Every N minutes it re-scrapes only sales over a short rolling window and re-promotes, so late-settling values (a Talabat commission landing hours later) are caught within the hour. Re-enabled at 60 after the 2026-08-30 pool-exhaustion incident was fixed (the sweep now releases its DB connection before the per-channel reauth wait). `0` = daily only |
| `AGGREGATOR_SALES_ROLLING_HOURS` | `36` | That refresh's window, in hours back from now. 36 covers all of yesterday plus today across the Dubai/UTC offset |
| `AGGREGATOR_COVERAGE_BACKFILL_DAYS` | `7` | Standing multi-day coverage backfill. The daily pass looks back only `AGGREGATOR_LOOKBACK_DAYS` and the rolling refresh only `AGGREGATOR_SALES_ROLLING_HOURS`, so a session outage longer than either leaves the business dates it spanned permanently uncovered — the recurring "2-3 aggregator orders short vs the portal" hole. This pass re-pulls any still-uncovered date in the last N days once the session is live again (idempotent, SALES only; skips push-only Keeta and never wakes a dead login). `0` = disable |
| `AGGREGATOR_COVERAGE_BACKFILL_MINUTES` | `60` | How often that backfill checks for gaps. Cheap query + idempotent re-pull, so hourly is ample. `0` = disable (safety valve) |
| `AGGREGATOR_AUTODELIVER_STALE_HOURS` | `8` | Safety net: book any aggregator order stuck in `out_for_delivery` longer than N hours to `delivered`. The delivered rung comes only from the channel scrape (the GrubOps live push stops at out_for_delivery), so a missed scrape row (e.g. Talabat's export dropping a block of orders, 2026-09-17) strands an order forever. 8h is well past any real delivery. `0` = disable |
| `AGGREGATOR_TIMEOUT_SECONDS` | `20.0` | Aggregator HTTP timeout |
| `AGGREGATOR_REQUESTS_PER_SECOND` | `1.0` | Ceiling on outbound calls per marketplace (PerimeterX/Akamai). `0` disables |
| `TALABAT_ORDER_DETAIL_ENRICH` | `true` | Overlay real per-line prices onto direct-Talabat orders. The Report Builder CSV omits per-line money, so a **multi-item** Talabat order lands with every line at 0 (header total still correct); when on, the sales sweep fetches `ListOrders` (for the exact placed timestamp) + `GetOrderDetails` and rewrites the lines, guarded by a reconciliation to the order total. Read-only against the portal, fail-soft (any error keeps the CSV line). Only affects Al Karama — Foodics branches (Sharjah/Barsha) are rebuilt from the GrubOps push |
| `TALABAT_RETURN_PIN_ENABLED` | `true` | Read Talabat's **return PIN** for orders cancelled after the rider collected them (picked up, never delivered): on demand when the GrubOps cancellation lands, and on the hourly sales refresh as the backstop. Stored on `marketplace_returns`, shown on the register (Handed over tab, order list, printed return docket) and the admin order page. Read-only, a handful of portal calls a week, fail-soft |
| `CATALOG_SYNC_READ_ENABLED` | `false` | Gate on the catalog-sync **read** side (fetch each integrator's live menu/hours + compute drift). Off until watched — it opens marketplace sessions. Storefront only |
| `CATALOG_SYNC_ENABLED` | `false` | Master gate on every catalog-sync **write** (Foodics Grubtech group/price tag, per-portal menu, hours fan-out). Off keeps the push endpoints 503; even on, Phase-1 push is a dry run |
| `BRANCH_HOURS_SYNC_LIVE` | `false` | Takes the **working-hours** fan-out live on its own (still under `CATALOG_SYNC_ENABLED`). `false` = dry-run (branch_hours_sync records every branch/channel payload but POSTs nothing); flip to `true` only after the VM dry-run is audited. Echoed to the worker's Keeta hours job |
| `CATALOG_SYNC_ENFORCE_PRICE_PARITY` | `true` | Policy: the Foodics Grubtech price-tag price must equal the product price — any difference is flagged drift (no seasonal-uplift exceptions) |
| `CATALOG_SYNC_SWEEP_MINUTES` | `0` | Cadence (minutes) of the autonomous catalog-sync sweep (read → propose → drift). `0` disables it; still no-ops unless `CATALOG_SYNC_READ_ENABLED`, and only approves mappings when `CATALOG_SYNC_ENABLED`. Leader API slot only |

**Keeta daily browser pull.** Keeta is the only channel that needs a browser (its
requests are `mtgsig`-signed in-page). Deliveroo and the other httpx channels
authenticate themselves inside the API's daily sweep and need no worker. It runs
on this VM as the `aggregator-worker` compose service under the `worker` profile —
**not** started by `up`. A cron (`/etc/cron.d/aggregator-warm`, installed from
`apps/aggregator-bootstrap/deploy/aggregator-warm.cron` on every deploy) runs it
once a day at **22:00 Asia/Dubai** (`TZ=Asia/Dubai` in the cron file — the VM
clock is UTC; without that line the job silently ran at 02:00 Dubai):
`docker compose -f docker-compose.prod.yml run --rm aggregator-worker
warm-sessions --channel keeta`. A plain **cold start**, not a keep-alive — the
container hydrates Keeta's captured session, pulls the orders in-page, pushes
them, and exits, so headless Chrome is alive only for the ~30 s pull (the VM has
2 GB RAM). 22:00 DXB lands the day's orders ~1 h before the API's
`AGGREGATOR_RUN_HOUR_DXB=23` sales/finance/promote pass (same Dubai timeline —
one cron for Keeta, API self-schedules an hour later). Check it: `sudo cat
/etc/cron.d/aggregator-warm`, `journalctl -t aggregator-keeta-pull`, and
`aggregator_session.last_warmed_at`. A **dead** session needs a one-off headed
`login` from a laptop; the health log surfaces it.

**Item map review queue (`external_item_map`).** Promotion maps each scraped line
to a catalogue product: an **approved** `external_item_map` override wins, else a
direct name/SKU match, and every name it meets is recorded as an *unapproved*
proposal (like the GrubOps map — a guess never attaches on its own). Curate it:
```sql
-- unmapped or unreviewed names, worst first (no product guessed):
SELECT system, external_name, product_id, match_method FROM external_item_map
  WHERE NOT approved ORDER BY (product_id IS NULL) DESC, system, external_name;
-- approve a correct guess, or point a name at the right product then approve:
UPDATE external_item_map SET product_id='<product-uuid>', mm_kind='product',
  match_method='manual', approved=true, approved_by='<you>' WHERE id='<row>';
```
Until a name is approved, promotion still uses its direct name match (so exact
matches work immediately); an unmatched line stays `product_id` null and moves no
stock until mapped here. Names key on a normalised (lower-cased, trimmed) form, so
size-suffixed variants (`… (500 grams)`) are the usual thing to map by hand. A
future admin screen will replace the SQL (the GrubOps map has one to mirror).

```bash
gh secret set GRUBOPS_USERNAME --repo hussu97/mm-ecommerce
gh secret set GRUBOPS_PASSWORD --repo hussu97/mm-ecommerce
gh secret set GRUBOPS_SYNC_ENABLED --repo hussu97/mm-ecommerce
```

#### Slider (the third courier)

Slider is **live for everyone** in its zones. The pilot allow-list
(`SLIDER_TRIAL_EMAILS`) and the free delivery it carried are gone: a Slider zone
resolves to Slider whenever the credentials are present, exactly as a
`noon_send` or `lalamove` zone resolves to its own courier, and the customer
pays the zone's fee like anyone else. The only fallback left is the one every
courier has — an absent credential or a refusal at booking drops the order to
noon Send inside Sharjah, Lalamove elsewhere, so a paid order is never stranded.

| Secret | Value | Notes |
|--------|-------|-------|
| `SLIDER_API_KEY` | from the Slider dashboard | `sk_live_…`. The sandbox and the `SLIDER_ENV` selector were removed when the pilot went to production, so there is one host now. Swap it and `SLIDER_ACCOUNT_ID` together. Sent as `X-Slider-Key` — their API ignores a Bearer token, and answers one exactly as it answers no credentials at all. Empty means every Slider zone falls back, exactly as an empty Lalamove or noon Send key does. Not an outage |
| `SLIDER_ACCOUNT_ID` | from the Slider dashboard | Sent in the request **body** as `account_id`; an `X-Account-Id` header is ignored. This is the **production** account, not the sandbox one it was proved against |
| `SLIDER_WEBHOOK_TOKEN` | a secret you generate | Set the same value in Slider's dashboard. **Enforced** — an empty token rejects every push, unlike `NOON_SEND_ENFORCE_WEBHOOK_KEY` |

The rest fall back in the deploy workflow:

| Secret | Falls back to | Notes |
|--------|---------------|-------|
| `SLIDER_TIMEOUT_SECONDS` | `8` | |
| `SLIDER_BIKE_MAX_KM` | `35` | **Road** kilometres, and half of the vehicle rule: a bike only if the drop is in the *same emirate* as the kitchen **and** within this. See the open question below |
| `SLIDER_DETOUR_FACTOR` | `1.44` | Straight line to road distance, measured over the 97 areas of the fare survey. Used only when Slider has not told us a distance itself |
| `SLIDER_WEBHOOK_HEADER` | `X-Slider-Token` | Must match the "Token Header Key" field in Slider's dashboard, which ships **empty** — set it explicitly or the token may never be sent |

The host is fixed at `https://api.slider-app.com/v1` in `slider_provider.BASE_URL`
(confirmed live 2026-08-21, `POST /v1/deliveries/fare` answers 401
unauthenticated). If it ever moves, that is now a code change and a deploy — the
absolute-origin `SLIDER_ENV` override that used to fix it without one went with
the sandbox.

```bash
gh secret set SLIDER_API_KEY --repo hussu97/mm-ecommerce
gh secret set SLIDER_ACCOUNT_ID --repo hussu97/mm-ecommerce
gh secret set SLIDER_WEBHOOK_TOKEN --repo hussu97/mm-ecommerce
```

> **The VM's egress IP was the last blocker, and it is resolved (2026-09-04).**
> Slider allowlisted `34.18.98.2` on their production API. The same
> `POST /deliveries/fare` from the VM now returns a live fare instead of the
> `awselb/2.0` `403` HTML page it used to — re-probe any time from the live api
> slot with `provider.fare`, or from the VM:
>
> ```bash
> curl -sS -o /dev/null -w '%{http_code}\n' -X POST \
>   https://api.slider-app.com/v1/deliveries/fare \
>   -H 'User-Agent: MeltingMomentsCakes/1.0 (+https://meltingmomentscakes.com)' \
>   -H 'Content-Type: application/json' -d '{}'
> ```
>
> A `401`/`422` (JSON) means reachable; a `403` HTML page would mean the
> allowlist lapsed. The production key and account are valid and the integration
> works end to end.

**Fix in the Slider dashboard first.**

1. The production **Webhook URL** →
   `https://api.meltingmomentscakes.com/api/v1/webhooks/slider`.
2. The **Token Header Key** field ships **empty**. A token with no header key
   may not be sent at all, or may arrive in a header we are not reading. Set it
   to `X-Slider-Token`, matching `SLIDER_WEBHOOK_HEADER`.
3. Clear any staging webhook — the inert `/api/v1/webhooks/slider/staging` route
   was removed when the pilot went to production, so that URL is now a 404.

**Cutover (done).** The pilot allow-list is gone: a Slider zone routes to Slider
for everyone whenever the credentials are set, and there is no pilot free
delivery. To confirm a live deploy:

1. Set `SLIDER_API_KEY`, `SLIDER_ACCOUNT_ID` and `SLIDER_WEBHOOK_TOKEN`; there is
   no `SLIDER_TRIAL_EMAILS` any more (nor `SLIDER_ENV` / `SLIDER_STAGING_*`).
2. Confirm the config reached the container — the 2026-08-05 failure was secrets
   on the VM that no container was passed:
   `docker compose -f docker-compose.prod.yml exec api env | grep SLIDER`.
   Expect the three set values and the numeric fallbacks; expect **no**
   `SLIDER_TRIAL_EMAILS`, `SLIDER_ENV` or `SLIDER_STAGING_*`.
3. With the credentials present, every Slider zone is quoted, stamped and
   dispatched on Slider; only an absent credential or a booking refusal falls
   back (noon Send inside Sharjah, Lalamove elsewhere).

> **Verified end-to-end 2026-08-21 — create, fetch and cancel all work.** Run
> against the sandbox from a permitted IP: `POST /deliveries` returned
> `order_number` 62056867, `GET /deliveries/{order_number}` read it back, and
> `DELETE /deliveries/{order_number}` cancelled it. The booking path is proven,
> not merely spec-conformant.
>
> **They validate `vehicle_type` and then override it.** `banana` is refused
> with a 422 ("The selected vehicle type is invalid"), but `bike` and `any`
> both came back as `car`, priced as a car — on a route their own fare call had
> just offered a bike for. So the vehicle we ask for is a request, never a
> fact. `dispatch_order` records `vehicle_type` off the **create response** and
> prices off its `fare` for that reason: pricing off the tier we asked for
> would book a car, record a bike, and under-record the cost by the difference
> (AED 3.98 on the measured run). Whether this is a sandbox artefact or their
> real behaviour is worth asking them — it decides whether the bike tier is
> reachable at all, and with it whether the emirate rule below matters.

> **Answered 2026-08-21 — the bike does cross an emirate boundary.** Their live
> sandbox quotes Sharjah→Ajman (15.27 km) as `{"vehicle_type": "bike",
> "is_available": true, "delivery_fee": 19.62}`, and their published reference
> names exactly one bike constraint: a 35 km ceiling, with no emirate rule at
> all. `slider_service.vehicle_for` still refuses a cross-emirate bike, so we
> are booking cars we are not required to book — about AED 4 an order on this
> route. **Left unchanged deliberately**: it moves what a customer is quoted and
> which vehicle carries a cake, which is a commercial call, not a bug fix.
>
> **The API reference is `https://partners.slider-app.com/docs`.** Read it before
> changing anything here. Four separate field-level bugs in the first cut of this
> integration were all of the same kind — a plausible guess where a published
> name existed.

> **Open question, worth answering before opening the pilot.** Can Slider's bike
> cross an emirate boundary? Their `/deliveries/fare` says yes — it offered a
> bike for Sharjah→Ajman at 12 km and for nine Sharjah→Dubai routes out to
> 34.4 km. The code assumes no. It is worth about AED 5 an order across Ajman and
> Dubai, and if the answer is yes the only change is in
> `slider_service.vehicle_for`.
>
> **Resolved 2026-08-21 — the hostnames.** They were guessed as
> `api.staging.slider.ae` / `api.slider.ae`, and the whole `slider.ae` zone
> SERVFAILs, apex included: every booking would have failed as DNS. The real
> production host is `https://api.slider-app.com/v1`, now
> `slider_provider.BASE_URL`. (The sandbox pair
> `https://api-sandbox.slider-app.com/v1` and the `SLIDER_ENV` selector between
> them were removed when the pilot went to production.) Note the `/v1`: `_call`
> concatenates rather than `urljoin`, so a versioned base keeps its prefix.

**Registering a branch.** Which outlet a rider collects from is a property of the
branch, not of the deployment — Lalamove already reads the pickup coordinates and
phone from the same row. Each kitchen is registered with noon Send separately and
keeps its own code:

```bash
python -m scripts.register_noon_send_pickup                          # report all
python -m scripts.register_noon_send_pickup --branch K001 --create   # register one
```

The script reads the branch's pin, address and phone, refuses a location noon Send
says it cannot reach, and writes the returned code into
`branches.noon_send_outlet_code`. It is also visible and editable at
**Admin → Branches → noon Send outlet code**, which is where you would paste a code
issued out of band.

A branch with no code simply does not dispatch through noon Send — its orders fall
back to Lalamove, and the delivery row says which branch is missing a code. So when
Barsha Heights starts delivering, it is one script run and no deploy.

**What noon Send promises** is no longer part of a deploy. It lives in
`couriers.unbatched_promise_minutes` and is edited at **Admin → Delivery Zones →
Estimates**, alongside every batch group's minutes-to-door and the number of days
a third-party courier takes. On the release that introduces that screen — or from
a shell, when the change should land with the deploy rather than after it:

```bash
python -m scripts.set_courier_promise                                  # report all
python -m scripts.set_courier_promise --code noon_send --minutes 90    # 60 -> 90
python -m scripts.set_courier_promise --code third_party --days 2      # not next-day
```

Deliberately a script and not a migration: these are commercial figures, and a
migration that set one would re-set it on any environment restored from an older
dump — silently reverting whatever the shop had since chosen. Nothing already
quoted moves; what the shop said out loud is a record, and only the next promise
reads the new number.

**Closing a branch for a day** is **Admin → Branches → Holidays**. Whole days
only — a branch opening late is a change to its trading hours, which are fields
on the branch itself. Weekends are ordinary working days; only a dated row closes
the shop. The delivery estimate reads them, so a closure moves what customers in
that branch's zones are quoted from the next request onward: a batch run waits
for the next open day, a third-party handover does too, and a courier promising
minutes starts its clock at the next opening rather than now.

Two things have to be done by the noon RoD integrations team, not here:

1. **Register the webhooks.** Status →
   `https://api.meltingmomentscakes.com/api/v1/webhooks/noon-send`, rider
   tracking → `.../api/v1/webhooks/noon-send/tracking`.

   **Their staging environment sends no `X-API-Key`** — there is nowhere in it
   to configure one — so a keyless push is accepted. A push carrying the *wrong*
   key is still refused, which catches the realistic mistake of their production
   side holding a stale one. What guards the endpoint meanwhile is the task
   number: a push only moves an order we already dispatched under that
   `mp_task_nr`, and anything else is acknowledged and ignored. Give them
   `NOON_SEND_WEBHOOK_API_KEY` for production, where they can send it. Unlike Lalamove the
   path is not part of any signature, so it can be changed freely. The URLs are
   registered per environment, so moving to the production fleet means giving
   them to the integrations team again.
2. **The distance limit answers itself.** `GET /public/v1/configurations`
   reports the real cap for whichever key is configured, and the code now asks:
   `noon_send_service.max_distance_m()` takes the stricter of their number and
   `NOON_SEND_MAX_DISTANCE_M`, so their answer can only narrow the zone, never
   silently widen one nobody has redrawn.

   The three numbers that used to disagree: the integration doc says the
   standard partner limit is 15 km, the rate card prices bands out to 20, and
   the staging key answers **50 km**. Only the API is about our own account.
   Check production's with:

   ```bash
   curl -s -H "X-API-Key: $NOON_SEND_API_KEY" -H "X-Locale: en-ae" \
     https://food-api-team.noon.team/public/v1/configurations
   ```

   If it comes back under 20 km, nothing breaks — the guard narrows, those pins
   fall back to Lalamove at the same fee to the customer, and the only loss is
   the saving on the outer ring. To reclaim it, agree a wider cap with the
   commercial team (`sbhatti@noon.com`). To match the map to a permanently
   narrower cap instead, shrink `INNER_ZONE` in
   `scripts/build_delivery_zones.py` and republish: the guard and the radius
   have to move together or the zone claims addresses it cannot serve.

   The same call reports `cod_limit` and `prepaid_limit` in fils. **Production
   answers AED 500 and AED 2,500** (partner 135208, read live on 2026-08-05);
   staging said AED 300 and AED 5,000, so the prepaid ceiling went *down* by
   half on the real fleet. An order over AED 2,500 — a large wedding cake is not
   out of reach — is refused by `may_serve` and carried by Lalamove instead,
   which is correct but worth knowing before someone reports it as a bug. The
   numbers are read from the API at runtime, so this note is a record rather
   than a setting. `may_serve` refuses an order over either
   rather than letting task creation reject it.

There is no wallet to fund — billing is on the partner agreement. Once
`NOON_SEND_ENV=production`, orders are real: a rider is dispatched and a
cancellation is charged.

#### Apple Push — waking the POS registers

The APNs auth key is **team-scoped and account-wide**: one key serves every app
in the Apple team and both the sandbox and production hosts, and Apple caps an
account at two. So this is the *same* key the other apps already use — Key ID
`CWXGV3TWNY`, Team `2F94NY8R3T`, local copy at `~/.apns/AuthKey_CWXGV3TWNY.p8`.
Apple serves the `.p8` exactly once, at creation; if that file is lost the key
has to be reissued.

Empty means no push. Orders still arrive and the register still shows them when
it polls, so a missing key is a quieter shop rather than a broken one.

| Secret | Value | Notes |
|--------|-------|-------|
| `APNS_KEY_P8` | the `.p8`, **one line** | See the conversion below. A multi-line secret does not survive the `printf` into `.env` |
| `APNS_KEY_ID` | `CWXGV3TWNY` | The ten characters shown beside the key in the Apple portal |
| `APNS_TEAM_ID` | `2F94NY8R3T` | The `OU` of a signing certificate — *not* the ten characters in its common name |
| `APNS_ORDER_SOUND` | falls back to `new-order.caf` | Bundled in the app |
| `APNS_TIMEOUT_SECONDS` | falls back to `10` | |

```bash
# Flatten the PEM to one line with literal \n, then set it.
awk 'BEGIN{ORS="\\n"} {print}' ~/.apns/AuthKey_CWXGV3TWNY.p8 \
  | gh secret set APNS_KEY_P8 --repo hussu97/mm-ecommerce
gh secret set APNS_KEY_ID  --repo hussu97/mm-ecommerce   # CWXGV3TWNY
gh secret set APNS_TEAM_ID --repo hussu97/mm-ecommerce   # 2F94NY8R3T
```

One thing that must be done in the Apple portal, not here: **the Push
Notifications capability has to be enabled on both App IDs** —
`com.meltingmoments.pos` (the iPad register) and `com.meltingmoments.posmanager`
(the phone companion). Without it every send fails with `DeviceTokenNotForTopic`,
which does not mention the capability.

A 403 from APNs is almost always one of three things and never the device: the
wrong Key ID, the wrong Team ID, or the App Store Connect `.p8` instead of the
push one. Both download as `AuthKey_<ID>.p8` and nothing inside the file
distinguishes them.

#### Frontend URLs (used in email templates & CORS)

| Secret | Production value | Notes |
|--------|-----------------|-------|
| `WEB_URL` | `https://meltingmomentscakes.com` | Literal |
| `ADMIN_URL` | `https://admin.meltingmomentscakes.com` | Literal |

#### Backups & Observability

| Secret | Production value | Notes |
|--------|-----------------|-------|
| `BACKUP_GCS_BUCKET` | `melting-moments-cakes-backups` | GCS bucket created in Step 8 |
| `BACKUP_AGE_RECIPIENT` | `age1…` (public key only) | Step 8a. Dumps are age-encrypted to it. **Never** the identity/private key. Several: comma-separated, no spaces. Read by `scripts/backup-db.sh` on the host, so it is in `.env` but deliberately not in any compose `environment:` block. Empty = unencrypted backups |
| `GCP_PROJECT_ID` | `melting-moments-cakes` | Used by the `gcplogs` Docker driver to ship API logs to Cloud Logging. On GCE this is auto-detected — set it anyway so the `.env` write step is explicit. |
| `SENTRY_DSN` | `https://...@sentry.io/...` | DSN from Sentry project `mm-backend`. Used by the ecommerce API container. Frontend DSNs are configured directly in Vercel. |
| `SENTRY_ENVIRONMENT` | `production` | Tags every event, so a staging run does not read as a production incident |
| `SENTRY_TRACES_SAMPLE_RATE` | `0.1` | Share of requests traced for performance. `0` turns tracing off and leaves error capture alone |

#### Log retention

Everything here has a working default; a secret is only needed to change one.

| Secret | Falls back to | Notes |
|--------|---------------|-------|
| `LOG_RETENTION_DAYS` | `7` | Covers `webhook_logs`, `email_logs` and `webhook_events`. `webhook_logs` is the fastest-growing table in the database — noon Send push a rider position every 15-30 seconds per live task and every one is stored at full payload — so this bound is what makes that completeness affordable. It now also holds every Stripe and Ziina webhook; no payment history is lost when a row ages out, because `webhook_events` keeps the dedup ledger and `payment_transactions` keeps the outcome, both permanently. What ages out is the raw body |
| `AUDIT_RETENTION_DAYS` | `90` | Covers `audit_logs` only, and deliberately much longer. That table is not debugging output but the record of who changed what, and it is wanted exactly when somebody disputes a change weeks after it happened |

Swept hourly by a loop inside the API's own lifespan (`app/services/log_retention.py`),
which holds a Postgres advisory lock so only one worker in the deployment ever runs
one. There is no cron in this stack, and nothing that survives the container.

#### Timeouts and tuning

Everything here has a working default and none of them is a secret. They are
listed because the checklist is only useful if it is complete: a setting absent
from this page is one nobody knows they can change, and
`test_compose_env_allowlist.py` now fails if one is missing.

| Secret | Falls back to | Notes |
|--------|---------------|-------|
| `FIREBASE_TIMEOUT_SECONDS` | `5.0` | Fetching Google's signing certificates |
| `FIREBASE_MAX_AUTH_AGE_SECONDS` | `3600` | How long a phone proof stays reusable. Firebase keeps `auth_time` from the original sign-in, so without this a months-old session still looks freshly verified. `0` disables the check |
| `PHONE_VERIFICATION_TTL_SECONDS` | `2592000` | 30 days. Stops a customer verifying twice between saving an address and paying |
| `TURNSTILE_TIMEOUT_SECONDS` | `5` | Verifying a bot-check token with Cloudflare |
| `MAPBOX_TIMEOUT_S` | `5.0` | One Directions call for a driver ETA |
| `MAPBOX_MIN_ROUTE_INTERVAL_S` | `25` | Floor between route calls for one driver, so a chatty courier webhook cannot spend the Mapbox quota |
| `POS_REQUIRE_POS_HOST` | `true` | Whether the register API refuses a request that did not arrive on the POS hostname. Leave on |

#### Analytics (optional — leave empty to disable)

| Secret | Production value | Notes |
|--------|-----------------|-------|
| `UMAMI_API_KEY` | API key | Umami Cloud dashboard → Settings → API Keys |
| `UMAMI_WEBSITE_ID` | website UUID | Umami Cloud dashboard → website settings |

**Rollback**: If a bad deploy reaches production, trigger the `rollback.yml` workflow manually from GitHub Actions → dispatch. It accepts a git SHA (defaults to `HEAD~1`) and optionally runs `alembic downgrade -1` before rolling back.

---

## Step 14: Post-Deployment Smoke Test

Run these checks after completing all steps:

```bash
# API health check (verifies DB connectivity too)
curl https://api.meltingmomentscakes.com/health
# Expected: {"status": "ok", "service": "mm-api", "env": "production"}

# All backend containers healthy
ssh <VM> "docker compose -f /opt/melting-moments-cakes/docker-compose.prod.yml ps"
# Expected services: redis, postgres, api, pos-api, nginx, certbot — all Up

# Backup script
ssh <VM> "DEPLOY_DIR=/opt/melting-moments-cakes /opt/melting-moments-cakes/scripts/backup-db.sh"
# Should print "Deployment complete" and upload to GCS

# SSL certificate valid
echo | openssl s_client -connect api.meltingmomentscakes.com:443 2>/dev/null | openssl x509 -noout -dates

# Vercel deployments
# Visit https://meltingmomentscakes.com — storefront loads
# Visit https://admin.meltingmomentscakes.com — admin login loads
```

---

## Ongoing Maintenance

**Deployments**: Push to `main` → GitHub Actions SSHes into GCP VM and runs `deploy.yml` (API only). Vercel auto-deploys web + admin.

**Manual deploy**: SSH into VM and run `DEPLOY_DIR=/opt/melting-moments-cakes bash scripts/deploy.sh`.

**SSL renewal**: Handled automatically by the `certbot` container (runs every 12 hours).

**Database backups**: `hussainabbasi786110`'s cron runs `scripts/backup-db.sh` at
02:00 UTC daily, keeping the newest `KEEP_BACKUPS` (default 5) dumps **both**
locally in `/opt/melting-moments-cakes/backups` and offsite in
`gs://melting-moments-cakes-backups/backups/` — count-based, not age-based, so the
prune leaves the last 5 whenever they were taken and never lets a quiet week age
out the only copies. The GCS prune is best-effort and never fails the backup;
the local prune always runs. `deploy.yml` takes an extra one before every
migration, and that run prunes too, so several deploys in a day still leave only
the last 5 in each place. (A bucket lifecycle rule, if any, is now redundant with
the script's own count-based prune — either bound is safe; the tighter wins.) With
`BACKUP_AGE_RECIPIENT` set (Step 8a) every dump is `.sql.gz.age`, readable only with
the owner's offline identity; plain and encrypted dumps share the one rotation. Verify
offsite copies are still arriving with `gcloud storage ls -l
gs://melting-moments-cakes-backups/backups/` — the local dumps existing proves
nothing about the offsite ones, which is exactly how their absence went unnoticed
for five months.

**Disk snapshots**: `mm-backend-daily-snapshot` snapshots the boot disk at 03:00
UTC, 14-day retention. This is what covers losing the VM itself; the dumps live
on the same disk as the database and cannot.

**Disk housekeeping**: `deploy.yml` prunes images and build cache older than 12h
on every deploy, and caps the systemd journal at 200 MB. Container logs are
capped by `/etc/docker/daemon.json` (`max-size: 10m`, `max-file: 3`) — without it
a long-lived container's json log grows without bound, which one had done to
27 MB. That file applies to containers created *after* it is written, so a
container that predates it keeps its uncapped log until recreated.

**Postgres runtime settings**: the planner/observability settings in the
`postgres` service's `command:` (`random_page_cost`, `effective_cache_size`,
`jit`, `track_io_timing`, `log_min_duration_statement`,
`log_parameter_max_length`) only reach a running database when the container is
recreated, which no deploy does. All six are reloadable — on the VM's Postgres
16 their `pg_settings.context` is `user` (`random_page_cost`,
`effective_cache_size`, `jit`) or `superuser` (`track_io_timing`,
`log_min_duration_statement`, `log_parameter_max_length`), never `postmaster` —
so apply them live as `mm_user` (a superuser) with no restart:

```bash
gcloud compute ssh mm-backend --project=melting-moments-cakes --zone=me-central1-a \
  --command="docker exec -i melting-moments-cakes-postgres-1 psql -U mm_user -d mm_ecommerce -v ON_ERROR_STOP=1" <<'SQL'
ALTER SYSTEM SET random_page_cost = 1.1;
ALTER SYSTEM SET jit = off;
ALTER SYSTEM SET track_io_timing = on;
ALTER SYSTEM SET log_min_duration_statement = 500;
ALTER SYSTEM SET log_parameter_max_length = 0;
ALTER SYSTEM SET effective_cache_size = '512MB';
-- The running container was started with `-c effective_cache_size=192MB`, and a
-- command-line value outranks postgresql.auto.conf, so the line above changes
-- nothing until the next recreate (pg_file_settings even reports it "applied").
-- A per-database setting outranks the command line; it reaches NEW sessions.
ALTER DATABASE mm_ecommerce SET effective_cache_size = '512MB';
SELECT pg_reload_conf();
SQL
```

Verify from a fresh session (the other five values reach existing pooled
connections at their next statement; the per-database `effective_cache_size`
only reaches connections opened after it, i.e. within `pool_recycle` = 1 h or at
the next deploy cutover):

```sql
SELECT name, setting, unit, source, pending_restart FROM pg_settings
WHERE name IN ('random_page_cost','effective_cache_size','jit','track_io_timing',
               'log_min_duration_statement','log_parameter_max_length');
-- expect: 1.1 / 65536 (8kB = 512MB, source "database") / off / on / 500 ms / 0,
-- pending_restart false on every row.
```

To undo one: `ALTER SYSTEM RESET <name>; SELECT pg_reload_conf();` (and
`ALTER DATABASE mm_ecommerce RESET effective_cache_size;`). Once the container
has been recreated with the committed `command:`, the per-database
`effective_cache_size` is redundant and can be reset. Statements over 500 ms then
appear in `docker logs melting-moments-cakes-postgres-1` as `duration: … ms`, SQL
text only; `pg_stat_activity.application_name` says which process (`mm-api`,
`mm-scheduler`, `mm-pos-api`) holds each backend.

**Scaling**: Production is already an e2-small (2 GB). If that becomes a bottleneck, upgrade in-place: `gcloud compute instances set-machine-type mm-backend --machine-type=e2-medium --zone=me-central1-a` (requires VM stop/start). Raising Postgres `max_connections` past 30 belongs with that resize, not on the 2 GB box.
