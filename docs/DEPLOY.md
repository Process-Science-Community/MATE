# Deploying Mate to the uni VM

Production deployment to `mate.uni-muenster.de`, fronted by the FB4 reverse
proxy. For the local-`localhost` setup, see [`README.md`](../README.md) – this
doc only covers the server. **All VM access needs the FB4-DEV-VPN.**

## Quick reference (cheat sheet)

The daily-driver commands. The numbered walkthrough below is the full,
first-time setup. The prod overlay is always **both** compose files:

```bash
DC="docker compose -f docker-compose.yml -f docker-compose.prod.yml"
```

```bash
# Connect (compose stack lives in ~/mate)
ssh -p "$DEPLOY_PORT" "$DEPLOY_USER@$DEPLOY_HOST"
ssh-copy-id -p "$DEPLOY_PORT" "$DEPLOY_USER@$DEPLOY_HOST"   # once, to skip the password

# Deploy, from your laptop (details: "Updating a running deployment")
./scripts/deploy.sh --dry-run    # every check, changes nothing
make deploy                      # origin/main, if its CI gate is green
./scripts/deploy.sh --rollback   # back to the version before

# Run / stop / status
$DC up -d --build        # bring up (first boot ~10 min: module deps)
$DC ps                   # status
scripts/monitor.sh status # everything the alerting looks at (sudo: it reads /etc/mate)
$DC restart api          # restart one service
$DC restart proxy        # after a Caddyfile-only change
$DC down                 # stop (keeps volumes/data)
$DC down -v              # stop + WIPE all volumes: the app database (every account's metadata) and Keycloak users

# Logs
$DC logs -f api                 # follow API
$DC logs --tail=80 api web      # last 80 lines
$DC logs -f proxy keycloak
$DC logs --no-log-prefix api | grep '"level": "error"'   # one JSON object per line
```

Docker keeps 3 files of 10 MB per container.

- `NEXT_PUBLIC_*` change → needs `--build` (inlined into the client bundle).
- Caddyfile-only change → `$DC restart proxy`.

## How the two proxies fit together

```
        Internet
           │  https://mate.uni-muenster.de  (public cert on the uni proxy)
           ▼
   ┌──────────────────┐
   │  uni edge proxy  │   forwards :80 and :443  ──►  the VM's :443
   └──────────────────┘
           │  HTTPS (one pipe, one port)
           ▼
   ┌────────────────────────────────────────────────────────┐
   │  VM :443  →  proxy container (Caddy)                     │
   │  terminates TLS with the VM's own Let's Encrypt cert   │
   │  and routes by path:                                     │
   │    /api/v1/*, /health, /health/ready  →  api:8000        │
   │    /auth/*                →  keycloak:8080               │
   │    everything else        →  web:3000  (incl. /api/auth) │
   └────────────────────────────────────────────────────────┘
```

The uni edge proxy only knows "this hostname → that one port"; it can't split
your three services. The **on-VM Caddy container does that split** and
terminates TLS using the cert the uni dropped at
the VM's Let's Encrypt live dir (`$TLS_CERT_DIR`, set in `.env`). The public cert
(`pm-mate`) lives on the uni proxy; the VM cert just secures the
proxy↔VM hop, which is why Caddy binds by port and ignores the hostname
mismatch.

Result: the browser talks to a **single same-origin** `https://mate.uni-muenster.de`,
so the per-port CORS and `/etc/hosts` Keycloak hacks from the local setup are gone.

## Prerequisites

- Access to the department **dev VPN** (Cisco Secure Client; URL, username and OTP are in the team's internal deployment notes).
- SSH to the VM: `ssh -p "$DEPLOY_PORT" "$DEPLOY_USER@$DEPLOY_HOST"`.
  The real host, port and login are **not in this public repo** - put them in
  `scripts/deploy.env` (copy `scripts/deploy.env.example`); `scripts/deploy.sh`
  sources that file and refuses to run without it.
- Docker Engine + Compose v2 (≥ 2.24 for the `!reset`/`!override` merge tags) on the VM.
- The cert files present at `$TLS_CERT_DIR/{fullchain,privkey}.pem` and readable by the Docker daemon (root) – they are, by default. Certbot auto-renews them; a hook that `infra/install-ops.sh` installs makes Caddy read the new ones.

> **Image size note:** the api image bakes a Temurin 21 JRE (~150 MB layer) for
> JVM modules (`runtime: {kind: jvm}`, see `modules/PROTOCOL.md`). First pull
> after upgrading grows by that layer once; nothing else changes. JVM module
> jars (e.g. `modules/performance_java/dist/`) ship in the repo – no build
> tooling needed on the VM.

## Files this deployment adds

| File | Purpose |
| --- | --- |
| [`docker-compose.prod.yml`](../docker-compose.prod.yml) | Prod overlay – adds the proxy, repoints URLs, drops public ports, pins compute and memory limits. |
| [`infra/caddy/Caddyfile`](../infra/caddy/Caddyfile) | TLS termination on `:443` + path routing. |
| [`scripts/sync-landing.sh`](../scripts/sync-landing.sh) + [`infra/systemd/`](../infra/systemd) | Keeps the public landing page in step with `origin/main` – see [Landing page auto-sync](#landing-page-auto-sync). |
| [`infra/bootstrap-vm.sh`](../infra/bootstrap-vm.sh) | First setup: `.env`, the production realm, backup and monitoring. |
| [`infra/preflight.sh`](../infra/preflight.sh) | Runs before every start: refuses missing or known secrets, hands `data/` and `modules/` to the user the containers run as. |
| [`scripts/deploy.sh`](../scripts/deploy.sh) | Deployment and rollback. |
| [`scripts/backup.sh`](../scripts/backup.sh), [`restore.sh`](../scripts/restore.sh), [`monitor.sh`](../scripts/monitor.sh) | Backup, restore, alerts. |
| `.env` (written by the bootstrap – see §4) | Secrets and what differs on this machine. |
| `/etc/mate/ops.env`, `/etc/mate/restic-password` | Settings of backup and monitoring; the key of the backups. |

## 0. Smoke-test the `:443` pipe first

Before deploying the app, confirm the uni forwarding + cert chain work
end-to-end. On the VM, serve a one-line page on `:443` with the real cert
(this exercises the same `tls <cert> <key>` mechanism production uses):

```bash
cat > /tmp/hello.Caddyfile <<'EOF'
{
	auto_https off
}
:443 {
	tls {$TLS_CERT_DIR}/fullchain.pem {$TLS_CERT_DIR}/privkey.pem
	respond "hello from pm-mate"
}
EOF

export TLS_CERT_DIR=<cert dir, same value as in .env>
docker run --rm -p 443:443 -e TLS_CERT_DIR \
  -v /etc/letsencrypt:/etc/letsencrypt:ro \
  -v /tmp/hello.Caddyfile:/etc/caddy/Caddyfile:ro \
  caddy:2-alpine
```

From your laptop (outside the uni net): `curl https://mate.uni-muenster.de`.
Seeing `hello from pm-mate` means the pipe is good. `Ctrl-C` to stop, then
proceed.

## 1. Clone on the VM

```bash
ssh -p "$DEPLOY_PORT" "$DEPLOY_USER@$DEPLOY_HOST"
git clone <repo-url> ~/mate && cd ~/mate
```

`docker-compose.prod.yml` and `infra/caddy/Caddyfile` come with the repo.
(`~/mate` is the path `scripts/deploy.sh` expects – override with `DEPLOY_DIR`
if you clone elsewhere.)

## 2. Secrets + realm – one command

```bash
sudo apt install -y jq restic          # openssl and curl too, if the image lacks them
TLS_CERT_DIR=<cert dir> MATE_ADMIN_EMAIL=<address> ./infra/bootstrap-vm.sh --no-start
```

It is safe to run again. It

1. writes `.env` with fresh secrets; an existing `.env` only gets what is missing (§4),
2. writes the **production realm** to `infra/keycloak/realm-prod/flows-funds-realm.json`
   (gitignored): the repo's development realm without its demo account, its placeholder
   identity provider and its localhost addresses, with the client secret from `.env`,
3. installs the nightly backup and the monitoring ([Backup](#backup), [Monitoring](#monitoring)),
4. starts the stack, unless `--no-start`. `--files-only` stops after step 2.

`MATE_ADMIN_EMAIL` creates the first platform admin; the one-time password is printed once at
the end. Without it, make one in the Keycloak console: create the user, then assign the realm
role `admin`. `PUBLIC_URL` sets another address than `https://mate.uni-muenster.de` in the
realm (the address in `docker-compose.prod.yml` changes separately).

Keycloak imports the realm **only on the first boot** (empty database). On a running instance
change realm settings in the admin console (`KEYCLOAK_ADMIN` / `KEYCLOAK_ADMIN_PASSWORD`),
which is reachable only [through an SSH tunnel](#keycloak-admin-console-ssh-tunnel-only).

**The development realm cannot be used in production.** Its client secret and demo account
are public. The prod overlay mounts `realm-prod/` instead, the preflight refuses the public
secrets, and for an instance that imported the development realm long ago the
`keycloak-config` service sets the client secret from `.env` on every start and disables the
demo account as long as nobody has changed its password.

### University login (skip the Keycloak form)

To send every login straight to the university's OIDC IdP and never render
Keycloak's own login page:

1. Register an OIDC client with the university. The redirect URI is Keycloak's
   broker callback, whose last path segment is the IdP **alias** (not the
   protocol):
   `https://mate.uni-muenster.de/auth/realms/flows-funds/broker/keycloak-oidc/endpoint`
   Keep the Keycloak IdP alias equal to that segment (`keycloak-oidc`) so this
   URI never has to be re-registered.
2. Configure the realm (IdP + redirect + silent first login) on the **running**
   Keycloak – the realm JSON only imports into an empty DB:
   ```bash
   UNIV_CLIENT_ID=... UNIV_CLIENT_SECRET=... \
   UNIV_DISCOVERY_URL=https://idp.uni-muenster.de/.../.well-known/openid-configuration \
   KC_SERVER=http://localhost:8080/auth \
     ./infra/keycloak/configure-university-idp.sh   # IDP_ALIAS defaults to keycloak-oidc
   ```
3. Set `KEYCLOAK_IDP_HINT=keycloak-oidc` in `.env` (already defaulted in
   `docker-compose.prod.yml`) and restart the `web` service.

Local realm accounts (break-glass, test or reviewer accounts) sign in through
MATE's **Login with email** button, i.e. `/login/start?local=1`, which omits the
hint. That only works while the browser flow's *Identity Provider Redirector* has
no default provider; the script leaves it unset unless `SET_DEFAULT_PROVIDER=1`.
Older runs of the script set it – `./infra/keycloak/create-reviewer-accounts.sh status`
reports it, and `CLEAR_IDP_REDIRECTOR=1 ./infra/keycloak/create-reviewer-accounts.sh`
removes it (university users are unaffected: the web app still sends the hint).
The Keycloak admin console (`master` realm) is never redirected. See
[`REVIEWER_ACCESS.md`](./REVIEWER_ACCESS.md) for the conference-reviewer accounts.

### Google, Microsoft and GitHub sign-in

Adds **Google**, **Microsoft** and **GitHub** to MATE's login page, next to the
university account and the email form, and to Keycloak's own login page (in the
platform's look: the `mate` theme maps their logos). Each provider needs an OAuth app
of its own; `infra/keycloak/configure-social-idps.sh` does the Keycloak side.

**1. Register an OAuth app per provider.** The callback is Keycloak's broker
endpoint; its second-to-last segment is the IdP alias (`google`, `microsoft`,
`github`) and must not change:

| Provider | Where | Callback URL | Notes |
| --- | --- | --- | --- |
| Google | Cloud Console → APIs & Services → *OAuth consent screen*, then *Credentials* → OAuth client ID, type *Web application* | `https://mate.uni-muenster.de/auth/realms/flows-funds/broker/google/endpoint` | Consent screen *External*, scopes `openid email profile`; **publish it** – in *Testing* only listed test users can sign in. `GOOGLE_HOSTED_DOMAIN` limits sign-in to one Workspace domain. |
| Microsoft | Entra admin center → App registrations → New registration, platform *Web* | `https://mate.uni-muenster.de/auth/realms/flows-funds/broker/microsoft/endpoint` | *Supported account types* must match `MICROSOFT_TENANT` (below). Client secrets expire (24 months at most): create a new one and re-run the script. The default delegated permission `User.Read` is enough. |
| GitHub | Settings → Developer settings → OAuth Apps → New | `https://mate.uni-muenster.de/auth/realms/flows-funds/broker/github/endpoint` | An *OAuth App*, not a GitHub App. It takes one callback URL, so dev and prod need an app each. Keycloak reads the primary email through the `user:email` scope – do not narrow it. |

**2. Provision Keycloak** on the VM. Idempotent; a provider without credentials is
skipped, never deleted:

```bash
KC_SERVER=http://localhost:8080/auth WEB_URL=https://mate.uni-muenster.de \
GOOGLE_CLIENT_ID=... GOOGLE_CLIENT_SECRET=... \
MICROSOFT_CLIENT_ID=... MICROSOFT_CLIENT_SECRET=... MICROSOFT_TENANT=... \
GITHUB_CLIENT_ID=... GITHUB_CLIENT_SECRET=... \
  ./infra/keycloak/configure-social-idps.sh
```

`MICROSOFT_TENANT` has no default because it must equal what the app registration
allows and because it is a trust decision: a tenant id or domain (one organisation,
whose admins vouch for its emails), `organizations` (work/school accounts of any
organisation), `consumers` (personal accounts) or `common` (both). With
`organizations` and `common`, anyone who can create a tenant can make Microsoft assert
**any** email address. Prefer one tenant or `consumers` where that fits.

**3. Show the buttons.** Set `KEYCLOAK_SOCIAL_IDPS=google,microsoft,github` in `.env`
(only the providers just provisioned) and `$DC up -d web`. Empty, the default, changes
nothing: no buttons, no Profile card.

**One person, several emails, one account.** MATE keys everything on the Keycloak
subject, so every sign-in identity is its own account until they are connected.
The setup keeps that safe and repairable:

- A provider sign-in whose **email or username already belongs to an account** stops on
  "An account with this email already exists" – it never attaches to it. A provider's
  email is not proof of owning the account behind it (Microsoft tenants assert any
  address), so linking on it would be an account takeover. The provider buttons use the
  flow `mate-social-first-login`: Keycloak's "first broker login" with *Handle Existing
  Account* disabled and *Create User If Unique* required.
- People **connect** methods while signed in, under *Profile → Sign-in methods*:
  *Connect* sends them through the provider and attaches that identity to this account,
  whatever email it carries (the account keeps its own: `syncMode` is `IMPORT`), and
  *Disconnect* removes one. Keycloak refuses an identity another account already uses,
  and refuses to remove the last way in unless the account has a password.
- Two existing accounts **cannot be merged**: logs, dashboards and settings belong to one
  account. Whoever ended up with two keeps one, signs in to it and connects the
  methods of the other; the other account's data stays with it (an admin can delete it
  under *Admin → Users*).
- The login page says it and remembers the last door used ("Last used"). The same cookie
  makes the hands-free re-sign-in after a session ends go back through that door instead
  of always the university.
- The residual risk is Microsoft's multi-tenant email: a stranger can create a MATE account
  carrying a colleague's address before the colleague ever signs in. Providers never merge
  into it, but the university IdP keeps Keycloak's stock first-login flow, which offers *Add
  to existing account* for a matching email – a colleague who accepts it would share that
  account. One tenant or `consumers` removes it.
- No SMTP is needed for any of this.

Other things to know:

- Every sign-in sends `prompt=login`, which Keycloak passes on. Microsoft re-asks for
  credentials; for GitHub the script pins `select_account` (its only documented value),
  which shows the account picker; Google accepts `login` but does not document it, so
  check §6 step 9 once. A provider's own session is outside MATE's reach.
- `configure-university-idp.sh` with `SET_DEFAULT_PROVIDER=1` (and every run of it
  before that flag existed) sets a default provider on the browser flow's *Identity
  Provider Redirector*. With it, "Login with email" and every direct Keycloak sign-in
  (an MCP client's) lands on the university whatever the hint says, and Keycloak's own
  provider buttons never show. The new script warns when it finds one; clear it under
  *Authentication → Flows → browser → Identity Provider Redirector → settings*.
- Locally, GitHub is the easiest to try: its callback URL may be plain `http`. Google
  and Microsoft accept `http` only for `localhost`, while the compose Keycloak pins its
  hostname to `keycloak`: try those on the VM, or against a Keycloak served on
  `localhost`.
- Roles belong to the account, so a connected method signs in with the same `admin` role.

### Login theme

Keycloak's own pages (email & password sign-in, the provider buttons, forgot
password, update password, errors) render in the platform's look through the `mate` theme in
`infra/keycloak/themes/mate/`. The base compose mounts it into the container and
the realm selects it with `loginTheme`. The realm JSON only imports into an empty
DB, so the `keycloak-config` one-shot re-applies `loginTheme=mate` on every deploy
(§6, step 6). After changing the theme, `$DC restart keycloak`; returning browsers
pick up new CSS within an hour (`KC_SPI_THEME_STATIC_MAX_AGE` in the prod overlay).
How it is built and how to change it: `infra/keycloak/themes/README.md`.

## 3. cv4cdd model (optional)

The model (~0.5 GB) is not in the repo. As an administrator, upload it as a `.tar.zst` archive on the
settings page of **CV4CDD - Concept Drift Detection** (module page → Configure →
*Detection model*). It is unpacked into `modules/cv4cdd/model/` on the host and
shared by all accounts; each account selects which model it uses. No extra mount is
needed. Without a model, disable the module.

## 4. `.env`

The bootstrap (§2) writes it. Production does not start when one of them is missing (`MATE_*` have
the default 1000), and not when a password is shorter than 12 characters or a default from this repository.

| Variable | Notes |
| --- | --- |
| `TLS_CERT_DIR` | Directory with `fullchain.pem` and `privkey.pem`, e.g. `/etc/letsencrypt/live/<name>`. |
| `AUTH_SECRET` | Encrypts the session cookie. A new value signs everybody out. |
| `KEYCLOAK_CLIENT_SECRET` | Shared by the web app and Keycloak. Change it here and `$DC up -d`: `keycloak-config` tells Keycloak. |
| `APP_DB_PASSWORD`, `KEYCLOAK_DB_PASSWORD` | Read when the database is created, see [Rotating a database password](#rotating-a-database-password). The first is part of a URL: letters and digits only. |
| `KEYCLOAK_ADMIN_PASSWORD` | Login of the admin console (`KEYCLOAK_ADMIN`, `admin`). Read when the database is created; change it in the console first, then here. |
| `SECRETS_ENCRYPTION_KEY` | Encrypts stored AI keys and module passwords, see [Privacy settings](#privacy-settings). Written by the bootstrap; not required to start. Keep a copy. |
| `OPERATOR_ADDRESS`, `OPERATOR_REPRESENTATIVE`, `OPERATOR_EMAIL`, `PRIVACY_CONTACT` | Shown in the Impressum and the privacy policy. Not written by the bootstrap; administrators see a warning while they are empty. |
| `MATE_UID`, `MATE_GID` | The user the api and web containers run as: the owner of this checkout (`id -u`, `id -g`). |

The public addresses are set in `docker-compose.prod.yml`, so they don't belong in `.env`.

### Rotating a database password

A database keeps the password it was created with. A deployment gives it the one in `.env`, so
changing `.env` before one is enough. Without a deployment, tell it the new one, then `.env`:

```bash
new=$(openssl rand -hex 24)
docker exec mate-app-db psql -U mate -d mate -c "alter user mate password '$new'"
# the other one: docker exec mate-keycloak-db psql -U keycloak -d keycloak -c "alter user keycloak password '$new'"
sed -i '/^APP_DB_PASSWORD=/d' .env && echo "APP_DB_PASSWORD=$new" >> .env     # or KEYCLOAK_DB_PASSWORD
$DC up -d
```

Between the second and the last command the platform keeps its open connections but cannot open
new ones, so do it in one go.

### Who owns the files

The api and web containers are not root: they run as `MATE_UID`. Before every start the
`preflight` service hands files in `data/` that belong to somebody else, and files in
`modules/` that belong to root, to that user. An installation whose containers ran as root is
converted by its first start; nothing has to be done by hand. It stops with a message when
`modules/` belongs to a third user, because then `MATE_UID` is wrong.

### Privacy settings

- **An existing `.env` wins over the new defaults.** `USER_TRACKING_ONBOARDING=force` is
  read as `on` (the API logs a warning), but `JOB_RETENTION_DAYS=0` still means "keep all
  jobs": remove the line or set 90. After the update every account sees the tracking notice
  once, and nothing is recorded for it before the answer.
- **First start.** Usage events older than `USAGE_RETENTION_DAYS` are deleted, and content in
  the remaining old events (texts, labels, typed values) is removed. This runs in the
  background, in batches, and cannot be undone. `./scripts/deploy.sh --prepare` exports them before
  ([Once](#once-an-installation-from-before-2026-12-27)).
- **`SECRETS_ENCRYPTION_KEY`.** Keys stored in plain text by older versions are encrypted at
  the first start that has it; while it is empty or the wrong one, the start logs how many keys are
  in plain text or unreadable (`secrets.…`). Keep a copy outside the server: without it they are lost and
  users have to enter them again. To replace it, set `NEW,OLD`, restart, then remove `OLD`.
  Backups made before still hold the plain keys until they expire. An older MATE version
  cannot read encrypted keys, see [Once](#once-an-installation-from-before-2026-12-27).
- **Operator.** `/legal/imprint` and `/legal/privacy` mark empty fields, and administrators
  see a warning. Both texts describe what the software does; have them reviewed legally.
- **Deleted accounts** disappear from database backups when those expire
  (`BACKUP_RETENTION_DAYS`, 60, must cover the `BACKUP_KEEP_*` values in `/etc/mate/ops.env`:
  8 weekly backups by default). A restored backup or dump does not bring them back: every deletion
  is also a line (time, account id) in `data/deleted-accounts.txt`, and the start deletes those
  accounts again. Lines are kept for 90 days, so no backup may be older (`BACKUP_KEEP_MONTHLY`).

## 4a. Resource limits & multi-tenant fairness (optional)

**Containers.** The prod overlay divides 15 GiB and 4 cores: api 7 GB and 3 cores, module
sandbox 2 GB and 1 core, Keycloak 1 GB, web 768 MB, the databases 512 MB each, proxy 128 MB.
That is 11.9 GiB; the rest is for the system, the page cache and the image build of a
deployment. Neo4j and ProM (3 GB each) do not fit in addition: lower the api's limit when you
turn one on. If the machine runs out of memory anyway, the kernel ends a job before a database.

**Requests.** Caddy refuses larger bodies with `413`: 2 GiB for event logs and module uploads,
32 MB for the rest of the API and MCP, 5 MB for the web app and the login.

**Jobs.** One VM is shared across all tenants. These knobs bound how much CPU/RAM one user's
heavy module mining can take and stop a runaway offload from starving others. All
optional with safe defaults. Env names are the uppercased field names
(case-insensitive).

**On the VM, `.env` changes only `WORKER_CONCURRENCY` and
`JOB_EXECUTION_TIMEOUT_SECONDS`.** The prod overlay sets `MODULE_PROCESS_POOL_SIZE=2`,
`MAX_OFFLOADS_PER_USER=1`, `DUCKDB_THREADS=2` and `DUCKDB_MEMORY_LIMIT=2GB` itself; edit
`api.environment` in `docker-compose.prod.yml` to tune them. An admin can also change the
job slots live. The `.env` form below applies to the base stack and host dev.

```dotenv
# CPU offload (ctx.run_in_process – pm4py/networkx mining runs in its own process,
# one short-lived process per call, hard-killable by the job timeout).
MODULE_PROCESS_POOL_SIZE=4    # max concurrent offload processes (default min(cores, 8))
MAX_OFFLOADS_PER_USER=2       # per-tenant offload cap (default 0 = pool size, i.e. no per-user limit)

# A job (and its offloads) past this many seconds is force-stopped – now a real
# SIGKILL of the offload process, not just a flipped DB row.
JOB_EXECUTION_TIMEOUT_SECONDS=1800   # default 1800 (30 min); lower if every job is known-fast

# Parallel asyncio job slots (admin can also change this live at Settings → General → Jobs).
WORKER_CONCURRENCY=2          # default 2

# DuckDB, per query – stop one big-log query or a many-card dashboard from grabbing
# every core / all RAM.
DUCKDB_THREADS=4              # default 0 = all cores
DUCKDB_MEMORY_LIMIT=4GB       # default empty = DuckDB's own default
```

On a shared box set `MAX_OFFLOADS_PER_USER` **below** `MODULE_PROCESS_POOL_SIZE` so no
single user can hold every offload slot, and cap `DUCKDB_THREADS` / `DUCKDB_MEMORY_LIMIT`
so one query can't monopolise cores or RAM. Leaving them unset keeps single-tenant
behaviour (no per-user throttling).

These limits also cover pages that compute while the browser waits. The same question is
computed once, accounts take turns, and one place stays free for pages when background
jobs fill the rest. A request that gets no place within 25 seconds is answered with
`503` and `Retry-After: 5`; its computation keeps its place, so the next try joins it.
Imports have their own workers, and one file above 50 MB runs at a time. Parsing runs in a
child process, which Linux ends before the API when memory runs out.

### Storage and request limits

On by default, also in production. Every variable is in `.env.example`; a change needs
`$DC up -d api`.

| What | Default | What the user gets |
|---|---|---|
| Disk space and event logs per user (`USER_STORAGE_QUOTA_BYTES`, `USER_MAX_EVENT_LOGS`) | 5 GiB, 100 logs | `507` with the numbers. Admin → Users → a user sets other limits for that account. |
| Free space on the data volume (`STORAGE_MIN_FREE_BYTES`) | 5 GiB, at most a tenth of the volume | `507` for imports and calculations. Reading and deleting keep working. |
| One event log upload (`MAX_UPLOAD_BYTES`) | 2 GiB | `413` |
| Body of any other request (`MAX_REQUEST_BYTES`) | 10 MiB; module archives and module routes 50 MiB | `413` |
| Requests per user and minute (`RATE_LIMIT_*`) | 1200 in all, 60 imports, 30 AI, 20 exports | `429` with `Retry-After` |
| Module uploads and new API tokens per user and hour | 60 and 20 | `429` with `Retry-After` |
| Requests without a login, per address and minute | 600 | `429` with `Retry-After` |

- Limits count per account, so a class behind one university address does not share them.
  Only requests without a valid login count per address.
- `TRUSTED_PROXY_HOPS` says whose address that is. The prod overlay sets 1: Caddy replaces
  `X-Forwarded-For` with the address it sees, which is the university's proxy, so all
  requests without a login share one budget. To tell clients apart, let Caddy trust that
  proxy (`trusted_proxies`) and set 2 in the same change. 2 without it is wrong.
- A body limit in Caddy must be slightly above these values, or users get Caddy's bare `413`.
- The counters live in the API process: correct for exactly one api replica.

### Content Security Policy

The web app sends an enforced policy with a fresh nonce per page (`apps/web/lib/csp.ts`);
Caddy adds none to it. Scripts need the nonce, so injected markup cannot run code. Styles keep
`'unsafe-inline'`, because the graph and chart libraries position elements with style
attributes. A new external address that the browser should call must be added there. The
static landing page has the report-only policy from the `Caddyfile`.

## 4b. Graph sidecar (Neo4j, optional)

The `actor_performance` module (Event-Knowledge-Graph performance decomposition) needs a
Cypher engine. It ships as an optional compose **profile** – the default stack is unchanged.

```dotenv
# .env – enable the profile and rotate the password
COMPOSE_PROFILES=graph
NEO4J_PASSWORD=<openssl rand -hex 16>
# Heap for the graph engine. 2G default handles small/medium logs; the BPIC17
# paper dataset (~1.2M events) wants ~10G – size against the VM's free RAM.
NEO4J_HEAP=4G
NEO4J_MEMORY=6g    # the container's limit (default 3g): heap plus about 1-2 GB
```

Facts worth knowing:

- Stock `neo4j:5.26-community` + APOC **core** (auto-installed via `NEO4J_PLUGINS`). No
  APOC Extended, no custom image – the module imports via plain `LOAD CSV`.
- bolt (7687) is **never public**: loopback-only in the base file (for host-mode
  `make dev`), `!reset` to nothing in prod; the api container uses `bolt://neo4j:7687`.
- Data handoff is the shared `./data/neo4j-import` directory (api writes prepared CSVs,
  the server reads them as its import dir).
- Community edition = one database. The module uses the graph as **transient per-run
  scratch** (wipe → build → analyze → wipe) and serializes runs behind a module-global
  lock, so tenant isolation holds: results land only in the per-user module cache.
- Module connection defaults come from `MATE_NEO4J_URI` / `MATE_NEO4J_PASSWORD` /
  `MATE_NEO4J_IMPORT_DIR` (already wired in the compose api service); per-user module
  settings can override them.
- Host-mode dev without the compose stack: see `modules/actor_performance/README.md`
  for the single `docker run` command.

## 4b-2. ProM engine (optional)

The `prom_bridge` module runs ProM 6 plugins in a Java 8 sidecar. Optional compose
**profile** `prom`; profiles combine (`COMPOSE_PROFILES=graph,prom`).

```dotenv
# .env
COMPOSE_PROFILES=prom
MATE_PROM_TOKEN=<openssl rand -hex 16>   # required in production; the api gets the same value
MATE_PROM_MEMORY=3g                      # container limit; the JVM uses 75 % of it
```

- First `docker compose build prom` resolves ~220 MB of ProM packages from
  github.com/promworkbench/Releases and Maven Central (needs outbound network).
- Port 8095 is loopback-only in the base file (host-mode `make dev`) and not published
  in prod; the api uses `http://prom:8095` (`MATE_PROM_URL`).
- The engine holds uploaded logs and intermediate results in memory only, per user
  session, dropped after 2 h idle (`MATE_PROM_SESSION_IDLE_MINUTES`). Nothing is
  written to disk; results land in the per-user module cache.
- Packages are listed in `modules/prom_bridge/server/ivy.xml`; see the module README.
  Admins can also upload plugin jars in the panel; they are kept in the
  `prom-extensions` volume and load on the engine restart the panel triggers.

## 4b-3. Module sandbox (optional)

Lets users upload their own modules. An upload is unreviewed code, so it runs in the
`module-sandbox` container and nowhere else. All three values belong together; with one
missing, upload stays off and earlier uploads do not load.

```dotenv
# .env
COMPOSE_PROFILES=sandbox              # combines: graph,prom,sandbox
MODULE_SANDBOX_DIR=/sandbox
MODULE_UPLOAD_ENABLED=true
MODULE_SANDBOX_MEMORY=2g              # optional, for all uploaded modules together
MODULE_SANDBOX_MODULE_MEMORY=1g       # optional, for each of them (with its temporary files)
MODULE_SANDBOX_MODULE_CPUS=1          # optional, for each of them; the container has 2
```

- The container has no network, a read-only root, none of the platform's environment, and
  only `data/uploaded_modules` (read-only) and the `/sandbox` volume mounted. Each module
  runs as its own system user and gets a new private directory in `/tmp` at every start.
  It uses the api image, so there is nothing extra to build.
- The api hands a module a copy of the log it is asked about, in `/sandbox`, and deletes it
  after the call. The volume never needs a backup.
- The api is not root, so it opens a module's folder and log copies to that module's user with
  an access control list. The file system of `data/` and of Docker's volumes must support
  them; ext4 and XFS do. Where they are missing (some network file systems), uploaded modules
  do not start and say so. Docker Desktop on a Mac: set `MATE_UID=0` and `MATE_GID=0`.
- `make sandbox-check` starts a throwaway copy of the container and tries to break out of
  it. Run it before you turn this on and after every change to the sandbox.
- Each module has its own share, so one that takes too much does not hold up the others.
  Over its memory limit its worker is stopped, the call fails with that reason and the
  module starts again; after five stops with less than a minute between them it stays off
  until it is reloaded. Over its CPU limit it is slowed down. Keep the memory limit for one
  module at half of the container's or less. The container's `/tmp` (1 GB) is shared: a
  module that fills it is stopped only if its own limit is 1 GB or less.
- What it does not do: stop an attack on the Linux kernel (keep the host patched), or hold
  a module that hides its memory from the counting with real effort. Such a module can
  still fill the container and stop the other uploaded modules, but not MATE itself. Withdraw
  it and restart the container.
- Dependencies are installed by the api, which needs outbound access to pypi.org and, for
  the vulnerability check, api.osv.dev. Without osv.dev the report says so and the
  installation goes on.
- Approve, reject and withdraw under *Admin → Modules*. The process:
  [`MODULE_REVIEW.md`](./MODULE_REVIEW.md).

## 4c. S3 storage backend (optional – keep the VM volume small)

By default every event log and module result lives on the `./data` bind-mount,
so the VM volume grows with total-data-ever. Pointing the platform at an
S3-compatible bucket (uni Ceph RGW, AWS S3, MinIO, …) makes the bucket the
authoritative store and turns local disk into a bounded working cache.

The backend is configured **only** via `.env` – there is no admin UI and no
DB-stored config. Full variable reference + operational flows (enable on an
existing VM, fresh-VM restore, switch back): `docs/S3_OFFLOAD.md`. Minimal
Ceph-RGW example:

```dotenv
STORAGE_MODE=s3
STORAGE_S3_ENDPOINT=https://rgw.uni-muenster.de
STORAGE_S3_BUCKET=pm-mate
STORAGE_S3_ACCESS_KEY=<key>
STORAGE_S3_SECRET_KEY=<secret>
# path-style + SSL-on are the defaults; set a prefix to share the bucket
STORAGE_S3_PREFIX=prod

# Actually reclaim disk: bound the local cache and (after a dry-run soak)
# enable deletes. Without a budget S3 mode only mirrors – the VM stays big.
LOCAL_CACHE_MAX_BYTES=53687091200   # 50 GiB working set
CACHE_EVICT_DRY_RUN=false
```

After flipping an existing deployment to `s3`, recreate the api (a `restart`
keeps the old env – it must be `up -d`), then push the already-imported data up
once:

```bash
$DC up -d api                                             # recreate with the new env
$DC exec api python -m mate.api.storage.migration check   # probe the bucket
$DC exec api python -m mate.api.storage.migration to_s3   # copy-only, re-runnable
```

## 5. Bring it up

```bash
export MATE_COMMIT=$(git rev-parse HEAD)   # named in cited results; `make up` and deploy.sh do this
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
docker compose logs -f api      # first boot installs module deps – up to ~10 min (cv4cdd pulls TensorFlow)
```

Subsequent boots reuse the cached wheels under `data/uv-python/` and start in
seconds.

## 5a. What does *not* work out of the box

`bootstrap-vm.sh` + `up -d --build` gets you the full platform: schema
migration, realm import, all bundled modules (venvs + esbuilt panels), and JVM
modules (the fat jar is committed, the Temurin JRE is baked into the api image
– no JDK on the VM). The list below is everything that still needs a hand on a
fresh VM. Nothing here is a bug; each is an opt-in or a per-deployment secret.

| # | Not live yet | What to do |
| --- | --- | --- |
| 1 | **Neo4j sidecar** – the `graph` profile is off | `COMPOSE_PROFILES=graph` + `NEO4J_PASSWORD` (+ `NEO4J_HEAP`) in `.env`, then `$DC up -d` (§4b). Without it `actor_performance` is installed and visible but fails on run (setup screen). It has no precompute, so nothing fails on import. |
| 2 | **cv4cdd has no model** – `default_enabled: true` | Modules compute when opened, so its detect job **fails the first time someone opens it** (or a card that needs it) without a model (`modules/cv4cdd/module.py`, `_do_detect`). Upload a `.tar.zst` model (§3), pin one admin-globally (Admin → Controls), or disable the module/card. |
| 3 | **No account at all** unless you passed `MATE_ADMIN_EMAIL` to the bootstrap | Create one in the Keycloak console and assign the realm role `admin` (§2). |
| 4 | **University login** – the production realm has no identity provider | Run `configure-university-idp.sh` with real credentials (§2). Until then Keycloak shows its own form. An instance that imported the development realm still has its placeholder provider: **delete it first**, Keycloak ignores `providerId` on update. |
| 5 | **MCP server** – opt-in | `MCP_ENABLED=1`, `API_BASE_URL`, `MCP_OAUTH_CLIENT_ID=mate-mcp` in `.env`, then `$DC up -d api` – `restart` keeps the old env (see the MCP section). |
| 6 | **Keycloak admin client** – user deletion doesn't remove the Keycloak account | `configure-admin-client.sh` + `KEYCLOAK_ADMIN_CLIENT_SECRET` in `.env`, else that step no-ops (all Mate-side data is still purged). |
| 7 | **ProM engine** – the `prom` profile is off | `prom_bridge` is disabled by default and needs the engine (§4b-2). |
| 8 | **Module upload** – off | Needs the sandbox (§4b-3). |
| 9 | **Backup** – no target | `/etc/mate/ops.env`, see [Backup](#backup). The monitoring complains daily until it has one. |
| 10 | **Alerts** – no address | `ALERT_WEBHOOK_URL` in the same file, see [Monitoring](#monitoring). |

## 6. Verify (in order – each step rules out one layer)

```bash
# 1. Next.js reachable through the proxy
curl -I https://mate.uni-muenster.de

# 2. API reachable through the proxy, and able to work: database, disk, job runtime and
#    Keycloak's signing keys. It answers only ready / not_ready; the reason is in
#    `$DC logs api | grep readiness`, for admins at /api/v1/system/readiness
curl https://mate.uni-muenster.de/health/ready     # /health: only "the process is there"

# 3. Keycloak issuer is the PUBLIC URL (not `keycloak`/localhost) – if this is
#    wrong, the OIDC login loop breaks
curl https://mate.uni-muenster.de/auth/realms/flows-funds/.well-known/openid-configuration | grep '"issuer"'
#    expect: "issuer":"https://mate.uni-muenster.de/auth/realms/flows-funds"
```

Then in a browser:

4. Log in as the admin from §2 (`/login/start?local=1`; Keycloak forces a new
   password) – exercises the full OIDC redirect chain.
5. **Upload a log, run a job, and open Mate AI.** This confirms Server-Sent
   Events (live job/event updates and AI streaming) survive *both* proxies. If
   live updates stall but everything else works, the uni proxy likely buffers
   `text/event-stream` for this alias – that's the first
   thing to raise with FB4 IT.
6. **Confirm the realm-hardening one-shot ran.** The `keycloak-config` service
   patches `sslRequired`, the session lifetimes, the web client's secret and the `mate`
   login theme once per deploy, then exits:
   `$DC logs keycloak-config` → expect
   `realm 'flows-funds' hardening applied: sslRequired=EXTERNAL …`. A non-zero
   exit leaves Keycloak + app running but the realm unpatched — fix
   `KEYCLOAK_ADMIN_PASSWORD` and re-run `$DC up -d`.
7. **Log in once in Safari, not only Chrome.** Safari enforces cookie
   size/eviction more strictly. The server-side session store (`SESSION_STORE_DIR`
   on the web service, set in the prod overlay) keeps the auth cookie ~64 B so the full Keycloak token
   never chunks — without it Safari drops a chunk and loops between the app and
   `/login` (Chrome tolerates the same chunked cookie). See Troubleshooting.
8. **Sign out, then sign in again with each button.** Neither may let you
   straight back in: the email button must show Keycloak's own form and the
   university button the university's login page (`/logout` ends the Keycloak
   session and every sign-in sends `prompt=login`). If the university signs you
   in silently, its IdP ignores `prompt=login` – raise it with the IdP's
   operators; MATE already sends it.
9. **With Google / Microsoft / GitHub enabled** (`KEYCLOAK_SOCIAL_IDPS`): sign in with
   each button – a first sign-in creates an account (a GitHub name of one word asks for
   a last name), a later one returns to it – and sign out in between: none may let you
   straight back in (Google, Microsoft: `prompt=login`; GitHub: its account picker; a
   provider that signs you in silently ignores it). Then, signed in, *Profile → Sign-in
   methods → Connect* a second provider, sign out and in with it: same account, same
   data. Finally try a provider whose email an existing account already has: it must stop
   on the "already exists" page, not sign in.

> **Internal OIDC back-channel (no TLS bypass).** The web service sets
> `KEYCLOAK_INTERNAL_URL: http://keycloak:8080/auth/realms/flows-funds`, so its
> server-side Keycloak calls stay on the Docker network, and `apps/web/auth.ts`
> gives Auth.js all endpoints explicitly so it never fetches the public hostname
> (whose certificate the container cannot verify). The former
> `NODE_TLS_REJECT_UNAUTHORIZED=0` workaround is removed; do not add it back. After
> any change here verify a full login **and** a token refresh (leave a tab idle
> past the access-token expiry, then click — must not bounce to `/login`). A
> `[auth][error]` with a certificate or `fetch failed` cause in `logs web` means
> something is calling the public hostname server-side again.

## Updating a running deployment

From your laptop, on the FB4-DEV-VPN, with [`gh`](https://cli.github.com) signed in and
`scripts/deploy.env` filled in (a GitHub Action cannot do it: its runners are not on the VPN):

```bash
git switch main && git pull
./scripts/deploy.sh --dry-run
./scripts/deploy.sh
```

What it deploys is `origin/main`, never your local state, and it never pushes. It refuses
another branch, uncommitted changes, and a commit whose `CI gate` is not green. Then, on the VM:

1. It checks `.env` against the new version and builds the images from a separate checkout,
   tagged with the commit, and lets the new api read its settings. The platform still runs; if
   anything fails here, nothing has changed.
2. It waits up to 10 minutes for running jobs (`DEPLOY_WAIT_JOBS_SECONDS`), or fails.
   `--interrupt-jobs` does not wait: running jobs end as failed. Queued imports go on after
   the restart in any case.
3. It stops the api and web, dumps both databases, switches, starts and waits until the new
   version is ready. The interruption is usually a minute or two; a first start with new
   module dependencies takes longer.
4. It keeps the images of this version and the one before, and the last two dumps.

`--dry-run` ends after the checks and lists the migrations and jobs. If the connection breaks,
the deployment goes on; its log is in `~/mate/.backup/deploy/`.

### Rolling back

```bash
./scripts/deploy.sh --rollback
```

It goes one version back, without a build, and chooses the way for the database:

| Situation | What happens to the database |
| --- | --- |
| The deployment ran no migration | Nothing. |
| It ran one and the platform was in use since | The newer version undoes its migration (`alembic downgrade`). Work done since stays, except what lived in the removed columns and tables. |
| It ran one and never became ready | The dump from before is loaded: nobody has used it since. |
| The migration refuses to be undone, or Keycloak's image changed | It stops and says so. `--rollback --restore-dump` loads the dump: **everything entered since the deployment is lost.** |

In every case it dumps the databases first. Files in `data/` are never rolled back.

### Once: an installation from before 2026-12-27

Its containers ran as root, its passwords were not checked, it has no off-site backup, and the
first start of the new version **deletes data for good**: usage events older than 90 days, text
in the remaining ones, and finished jobs older than 90 days. In this order:

1. **Copy first.** Let IT take a snapshot of the machine, or copy `~/mate/data` somewhere else:
   the first start changes the owner of every file, and there is no backup yet.
2. **On the laptop: `./scripts/deploy.sh --prepare`.** It restarts nothing and can run again. It
   exports the usage history to `.backup/deploy/usage-*.dump` on the VM (personal data: move it to
   where it may be kept, or delete it; `pg_restore` reads it), says how many finished jobs would go
   (`JOB_RETENTION_DAYS=0` keeps them) and writes what is missing or a known default into `.env`:
   `MATE_UID`, `MATE_GID`, `SECRETS_ENCRYPTION_KEY`, new passwords, `USER_TRACKING_ONBOARDING=on`.
   The old file is next to the export. From here until step 5 no `docker compose up` on the VM.
3. **On the VM: fill in what it lists** in `~/mate/.env`: the `OPERATOR_*` and `PRIVACY_CONTACT`
   values, and whatever it could not do. With the profile `graph` or `prom` also lower the api's
   memory limit (§4a). Copy `SECRETS_ENCRYPTION_KEY` into the team's password store.
4. On the laptop: `./scripts/deploy.sh --dry-run` names every setting that is still wrong.
5. `./scripts/deploy.sh`. It dumps both databases before it switches and gives them their new
   passwords. The dumps in `.backup/deploy/` hold the old usage data too; the second deployment
   after this one removes them.
6. On the VM: `sudo apt install -y restic && sudo ./infra/install-ops.sh`, then the
   [backup](#backup) from its step 1, and `sudo scripts/monitor.sh test`.

After a rollback saved AI keys do not work until the next upgrade, because the older version
cannot read encrypted ones; whoever needs one before enters it again.

### By hand

- Changing a `NEXT_PUBLIC_*` value needs `--build`: it is inlined into the client bundle.
- A changed `.env`: `$DC up -d`. A `restart` keeps the old environment.
- After editing only `infra/caddy/Caddyfile`: `$DC restart proxy`.
- Jobs get 45 seconds when the api stops; those still running then are marked as failed at the
  next start. Look first: `$DC exec app-db psql -U mate -c "select type, started_at from jobs where status = 'running'"`.
- The realm JSON is **not** re-imported once the Keycloak DB exists – change realm settings in the admin console, or remove only the Keycloak volume to re-import (drops all Keycloak users): `$DC rm -sf keycloak keycloak-db && docker volume rm mate_kc-data && $DC up -d`. Do **not** use `down -v` for this: it also deletes the app database.

## Landing page auto-sync

`https://mate.uni-muenster.de/` and `https://process-science-community.github.io/MATE/`
serve the **same** `landing/` directory, but they get it by different routes,
and only one of them is automatic by default:

| | Source | Updates when |
| --- | --- | --- |
| GitHub Pages | `landing/` on `main` | every push to `main` (`.github/workflows/pages.yml`) |
| `mate.uni-muenster.de/` | `LANDING_DIR`, bind-mounted into Caddy | the timer below – or a full deploy, if it isn't installed |

Without the timer the VM's copy only advances on `scripts/deploy.sh`, so the
site silently drifts behind Pages between deploys. GitHub can't push the update
to us – its runners aren't on the VPN – so the VM polls instead.

Install it once, on the VM:

```bash
cd ~/mate
sudo ./infra/install-landing-sync.sh
```

Then point the proxy at the synced copy and restart it:

```bash
echo 'LANDING_DIR=/srv/mate-landing/current' >> .env
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d proxy
```

### On a stack you don't want to recreate

The steps above need the proxy container recreated once, to pick up
`LANDING_DIR`. When the checkout is behind and recreating anything is
unwelcome - the legacy VM during the Kubernetes migration, say - point the sync
straight at the directory the proxy **already** mounts, the deploy clone's own
`landing/`. Nothing about `docker-compose` changes, and the running app
containers are never touched:

```bash
cd ~/mate
git fetch origin main
# Only these four paths. HEAD stays where it is, so nothing app-side moves.
git checkout origin/main -- infra/caddy/Caddyfile scripts/sync-landing.sh \
                            infra/systemd infra/install-landing-sync.sh
sudo LANDING_LIVE_DIR="$PWD/landing" ./infra/install-landing-sync.sh
docker compose -f docker-compose.yml -f docker-compose.prod.yml restart proxy
```

`restart` (not `up -d`) is the point: it re-reads the bind-mounted Caddyfile
without re-reading `docker-compose.yml`, so services the current checkout
doesn't know about can't be created by accident.

The trade-off: `landing/` in the deploy clone is now maintained by the timer,
so `git status` there shows it as modified. A later `scripts/deploy.sh` resets
it and the timer restores it within 5 minutes - it is self-healing, just noisy.

How it works:

- A systemd timer runs [`scripts/sync-landing.sh`](../scripts/sync-landing.sh) every 5 minutes.
- That script keeps a blobless sparse clone at `/srv/mate-landing/repo` (only `landing/` is checked out), resets it to `origin/main`, and `rsync`s it into `/srv/mate-landing/current`. `rsync` renames each file into place, so an in-flight request never sees a half-written page.
- **App code is deliberately not touched.** Advancing the deploy clone without rebuilding would leave the checkout ahead of the running containers; shipping code stays a `make deploy`.
- `LANDING_DIR` is unset for local dev, where the mount falls back to the repo's own `landing/`.

Check on it:

```bash
systemctl list-timers mate-landing-sync.timer
journalctl -u mate-landing-sync.service -n 20
```

The generated documentation site under `landing/docs/` is served at
`/docs` by the same `@landing` route, so it tracks the same way.

## MCP server (external AI tools on the platform)

This section is the **operator** view (enable, Keycloak, proxy). The
**consumer** reference – full tool catalog, scopes, client connection snippets,
conventions, troubleshooting – is [`MCP.md`](./MCP.md).

Opt-in. When enabled, the API mounts a [Model Context Protocol](https://modelcontextprotocol.io)
server at `/mcp` (streamable HTTP) for external MCP clients – Claude Code,
Claude Desktop / claude.ai, Codex, a customer's own agent. Since v2 this is the
**full platform, not a read-only viewer**: curated read tools plus scope-gated
write/control tools (import/rename/filter/delete processes, dashboards, job
control, watched folders, module config, account) and an OAuth-only `admin`
toolset. Raw event rows are never exposed by construction – tools run against
restricted module contexts that serve precomputed results and aggregates only
(the same wall as Mate AI).

- **Toolsets** (`MCP_TOOLSETS`, csv of
  `meta,processes,analysis,dashboards,jobs,watched,account,admin`): empty = all
  except `admin`; `all` = everything. Registration is boot-time – changing it
  needs an api recreate. `admin` is additionally request-gated (OAuth token
  with `admin` scope **and** `admin` realm role; a PAT can never reach it).
- **Scopes** (source of truth: `apps/api/src/mate/api/mcp/scopes.py`): one
  read/write pair per area – `processes:read|write`,
  `modules:read|write|manage`, `dashboards:read|write`, `jobs:read|control`,
  `watched:read|write`, `account:read|write` – plus `admin`. Every tool
  declares the scope it requires.
- **Read-only mode:** `MCP_READ_ONLY=1` (boot) doesn't register write tools at
  all; an admin can also flip read-only **live** at Settings → API & MCP –
  then write tools stay listed but refuse. Destructive tools are confirm-gated
  regardless: the first call returns a dry-run preview, execution needs a
  re-call with `confirm=true`.
- **Egress consent:** with `MCP_REQUIRE_EGRESS_CONSENT=1` (default) each user
  must opt in (Settings → API & MCP) before any tool returns their data – a
  local-first acknowledgement that data leaves the box.
- **Limits** (single-instance, in-process): per-user token bucket
  `MCP_RATE_LIMIT_PER_MINUTE`/`MCP_RATE_LIMIT_BURST` (120/40, 0 disables) plus
  a separate, tighter **write bucket**
  `MCP_WRITE_RATE_LIMIT_PER_MINUTE`/`MCP_WRITE_RATE_LIMIT_BURST` (30/10). A burst
  value only matters above its per-minute rate, so the defaults allow bursts of 120
  and 30;
  `MCP_MAX_CONCURRENCY_PER_USER`/`MCP_MAX_CONCURRENCY_GLOBAL` (4/32);
  `MCP_TOOL_TIMEOUT_SECONDS` (30). **Scaling out to >1 API replica needs a
  shared store** for these and stateful sessions – not built; call it out
  before HA.
- **Audit:** every tool call emits a structlog `mcp.tool_call` line (always,
  for SIEM) + a best-effort analytics mirror surfaced in the admin usage view.
  Prometheus at `GET /api/v1/system/mcp-metrics` (admin) –
  `mate_mcp_tool_calls_total`, `mate_mcp_tool_latency_seconds`,
  `mate_mcp_rate_limited_total`, `mate_mcp_active_calls`.

### Enable (prod)

In the VM `.env`:

```dotenv
MCP_ENABLED=1
API_BASE_URL=https://mate.uni-muenster.de
MCP_OAUTH_CLIENT_ID=mate-mcp     # after the OAuth step below; empty = PAT-only
# optional: MCP_TOOLSETS=…  MCP_READ_ONLY=1  MCP_REQUIRE_EGRESS_CONSENT=0
```

then **recreate** the api container: `$DC up -d api` – `restart` keeps the old
env. The api image does not bake `.env`: an MCP knob only reaches the container
through the `environment:` block in `docker-compose.yml`. That block now
interpolates every `MCP_*` var (it originally didn't – "set it in `.env`"
silently did nothing); if you add a new knob, add it there too.

Caddy already routes `/mcp` and `/.well-known/oauth-protected-resource` to the
api – both live at the API root, outside `/api/v1`, so without those matchers
they fall through to Next.js and 404. After editing the Caddyfile run
`$DC up -d --force-recreate proxy`: the file is bind-mounted, so a plain
`up -d` sees no config change and won't recreate the container.

Streamable HTTP is plain POST + SSE-style streaming – the same passthrough as
`/events` (§6 step 5); no WebSocket upgrade involved.

> **OAuth needs `API_BASE_URL`.** The discovery document and the
> `WWW-Authenticate` challenge are built **only** from `API_BASE_URL` (never the
> request `Host` header, to avoid pointing a client's login at a forged host).
> Without it, OAuth discovery is simply not advertised (PATs still work).

### Auth 1: personal access tokens (PATs)

Each user mints `mate_pat_…` at **Settings → API & MCP**, choosing scopes at
mint time (empty grant = all read scopes), and sends it as
`Authorization: Bearer mate_pat_…`. A PAT acts as its owner on that user's
data only (same tenant isolation as the rest of the platform) and is
**role-less by construction** – the admin toolset is unreachable with a PAT.
Admin governance at Settings → API & MCP (admin only; backed by
`GET/PUT /api/v1/system/mcp` and `/api/v1/admin/api-tokens`): live
enable/disable, live read-only, the mint policy
(`all_users` / `admin_only` / `disabled`), and an org-wide token list + revoke.

### Auth 2: OAuth 2.1 (SSO through Keycloak)

The MCP server is an OAuth **resource server** advertising Keycloak via
RFC 9728 (`/.well-known/oauth-protected-resource`, and
`WWW-Authenticate: …resource_metadata=…` on 401). A compliant client hits
`/mcp`, discovers Keycloak from the 401, runs auth-code + PKCE (interactive
login bounces through the WWU IdP exactly like the web app), and retries with
the resulting JWT – validated by the existing JWKS path (audience
`flows-funds-api`). Dynamic client registration is deliberately **off**: one
pre-registered public client, no self-service registration.

One-time setup, on the VM (the realm JSON is import-once – kcadm against the
running Keycloak is the real path):

```bash
KC_SERVER=http://localhost:8080/auth \
PUBLIC_BASE_URL=https://mate.uni-muenster.de \
  ./infra/keycloak/configure-mcp-client.sh
```

Idempotent. It creates/updates the public `mate-mcp` client (PKCE S256,
consent screen on, loopback + claude.ai redirect URIs), adds the
`flows-funds-api` audience mapper (without it every token fails `aud`
validation), creates one Keycloak client scope per MCP scope – the `*:read`
scopes attached as **defaults**, write/manage/control + `admin` as
**optional** – and maps the `admin` realm role onto the `admin` client scope
(the client runs `fullScopeAllowed=false`, so the role only rides along when
that scope is requested). Then set `MCP_OAUTH_CLIENT_ID=mate-mcp` in `.env`
and `$DC up -d api`; the client id + metadata URL surface in Settings →
API & MCP. Fresh installs (empty Keycloak DB) get the same client + scopes
from the realm JSON import.

Scope mapping at request time: the JWT `scope` claim is intersected with the
MCP taxonomy; a token carrying **none** of our scopes falls back to the read
scopes. `admin` needs the scope **and** the `admin` realm role on the same
token; PATs never qualify.

### Client setup

```bash
# Claude Code – PAT
claude mcp add --transport http mate https://mate.uni-muenster.de/mcp \
  --header "Authorization: Bearer mate_pat_…"

# Claude Code – OAuth: omit the header; Claude Code discovers Keycloak via the
# 401 resource metadata and opens the browser login (/mcp to authenticate).
claude mcp add --transport http mate https://mate.uni-muenster.de/mcp

# Codex CLI (a build with HTTP-server support)
codex mcp add mate --url https://mate.uni-muenster.de/mcp --bearer-token mate_pat_…
# Codex without HTTP support – stdio bridge:
codex mcp add mate -- npx mcp-remote https://mate.uni-muenster.de/mcp \
  --header "Authorization: Bearer mate_pat_…"
```

- **Claude Desktop / claude.ai (custom connector):** add `https://…/mcp` as a
  custom connector (OAuth; needs the public HTTPS origin), or paste the
  `mcpServers` JSON with a PAT – **Settings → API & MCP generates that snippet**
  with your URL filled in.
- **Smoke test:** `npx @modelcontextprotocol/inspector` → transport
  "Streamable HTTP", URL `https://…/mcp`, `Authorization: Bearer <PAT>` header
  → `tools/list` should answer.

### Security notes

- No anonymous access; the dev demo bypass is refused on `/mcp`, and running
  `DEMO_MODE=1` with MCP in production is logged loudly as a misconfiguration.
- PATs are role-less – platform administration over MCP is OAuth-only
  (scope + realm role), and minting is governed by the admin mint policy.
- Per-user egress consent gates all data egress (default on).
- Read-only twice over: boot env (write tools not registered) or live admin
  toggle (write tools refuse); destructive tools additionally require
  `confirm=true`.
- Browser-borne requests pass an **Origin allowlist** (CORS origins +
  `API_BASE_URL` + loopback) – the MCP-spec DNS-rebinding guard. Non-browser
  clients send no Origin and are unaffected.
- No raw event rows on this surface – restricted module contexts only.
- Audit trail: structlog `mcp.tool_call` (SIEM) + the admin usage view.

### Known limits

- Rate limits and MCP sessions are in-process – correct for exactly one api
  replica; add a shared store before scaling out.
- FastMCP's GET notification stream has no heartbeat, so the uni edge proxy
  may reap a long-idle GET stream. Tool calls travel over POST and are
  unaffected; verify after deploy and treat a reaped idle GET stream as
  cosmetic (clients reconnect).
- Boot-time knobs need `$DC up -d api`: `MCP_TOOLSETS`, `MCP_READ_ONLY` (as
  tool unregistration), rate/concurrency/timeout numbers. Live, no restart:
  enable/disable, read-only, mint policy (admin UI).

## Publishing a dataset (the course log)

The dataset hub (`/datasets`, `HUB_DATASETS_ENABLED`, default `true`) lets an admin publish
one of their own event logs as a catalogued, immutable dataset. Each user who clicks **Use this
dataset** gets their own copy (Parquet + the shipped module results, about 18 MB for the
1.2 M-event course log), so the 579 MB XES is parsed once, on the admin's account. Design and
decisions: [`strategy/dataset-hub-plan.md`](strategy/dataset-hub-plan.md).

Revisions live under `data/datasets/{id}/r{n}/` (in S3 mode mirrored like `users/`). Back it up
with the rest of `data/`. Students never write there.

**Step by step (prod, as an admin account that is not a `reviewer`):**

1. **Deploy** the release (`make deploy`). The api runs migration `0018_hub_datasets` on boot.
   Check `GET /api/v1/hub/status` returns `"enabled": true, "can_curate": true` for you.
2. **Import** the XES on `/processes` as your own log (peak about 2 GB RSS for the 2025 log;
   do it when nobody else is importing). Wait for `ready`; check the activity column on the
   Settings tab (26 activities for the 2025 log, not 5). For the 2020 log, note whether the
   `W_` activities have English or Dutch names: the modification note below must say so.
3. **Warm the shipped modules.** Open each course module that precomputes on import
   (`discovery`, `complexity`, `performance_over_time`, …) on the log and wait until it shows
   results. Keep the module settings at their defaults and leave no committed filter (Events tab).
   Only these results ship; `performance`, `conformance`, `process_comparison` compute per
   student on first open.
4. **Publish.** Settings tab → **Publish as dataset…**, with the card below. **External AI**:
   allowed. **Visibility: `private`** for now. The dialog lists the module results that will
   ship; a warning there means your settings differ from the defaults – reset and rerun first.

   | Field | 2020 log | 2025 log |
   |---|---|---|
   | Namespace / name | `process-thinking` / `credit-loan-application-2020` | `process-thinking` / `credit-loan-application-2025` |
   | Title | Process Thinking: Credit Loan Application 2020 | Process Thinking: Credit Loan Application 2025 |
   | Source URL | https://data.4tu.nl/articles/dataset/BPI_Challenge_2012/12689204 | https://data.4tu.nl/articles/dataset/BPI_Challenge_2017/12696884 |
   | Source DOI | `10.4121/uuid:3926db30-f712-4394-aebc-75976070e91f` | `10.4121/uuid:5f3067df-f10b-45da-b98b-86ae4c7a310b` |
   | License URL (4TU terms) | https://doi.org/10.4121/resource:terms_of_use | same |
   | Publisher | Eindhoven University of Technology (4TU.Centre for Research Data), `https://data.4tu.nl` | same |
   | License | 4TU General Terms of Use | same |
   | Tags | `process-thinking`, `loan-application`, `bpi-challenge-2012`, `course-variant` | same with `bpi-challenge-2017` |

   Summary: "Course variant of BPI Challenge 2012 (2017), adapted by the Chair of Information
   Systems and Business Process Management, University of Münster." Description starts with
   the modification note: "Course variant for *Process Thinking*. Timestamps were shifted to make
   the process more recent [2020 only, if the file has English `W_` names: and the workflow
   activities were translated to English]. This is not the original BPI Challenge data: cite
   the original when you publish results, and do not compare results with analyses of the
   original log." Citation (the 4TU page's own text, plus the course variant):
   "van Dongen, Boudewijn (2012): BPI Challenge 2012. Version 1. 4TU.ResearchData. dataset.
   https://doi.org/10.4121/uuid:3926db30-f712-4394-aebc-75976070e91f. Process Thinking course
   variant, Chair of Information Systems and Business Process Management, University of
   Münster, 2026." For 2025: `(2017)`, `BPI Challenge 2017` and
   `https://doi.org/10.4121/uuid:5f3067df-f10b-45da-b98b-86ae4c7a310b`.
5. **QA** with two other accounts: one ordinary user (Use → their copy opens; module pages open
   without a compute; a license banner shows on the process and module pages) and one
   `reviewer` (must get 404 on the dataset page: 4TU terms are not an open license).
6. **Set visibility to `public`** on the dataset page (curator panel). The chair agreed
   (2026-11-19) to publish both logs to every MATE account as clearly marked course variants;
   `reviewer` accounts still do not see them (4TU terms are not an open license). `restricted`
   (one team) stays available for other datasets.
7. **Announce** `https://mate.uni-muenster.de/datasets/process-thinking/credit-loan-application-2025`
   (and `-2020`).

**Takedown.** Curator panel → **Disable** (reason required): the dataset and every copy answer
`410` at once, jobs on copies are cancelled; **Enable** restores. **Purge** (only after disable,
type the slug) deletes the revision files for good; copies stay blocked and their owners can
delete them.

**Rollback.** `HUB_DATASETS_ENABLED=false` in `.env` + recreate the api container (`up -d api`;
the web reads the flag from `/api/v1/hub/status`): the hub routes and nav disappear, existing
copies stay governed (410/egress gates keep working). A schema rollback (`alembic downgrade
0017_rename_module_outputs`) refuses while any log row still points at a dataset, deleted copies
included: purge the datasets, delete the copies, then set `process_logs.dataset_revision_id` to
`NULL`. It also undoes `0019` and `0020`, so per-log module settings and module reviews are lost.

## User deletion (removing the Keycloak account)

Users delete their own account under Settings → Privacy, administrators any account under
Admin → Users. Both do the same. Published datasets and approved modules stay, without the
link to the account.

Admin → **Users** lists every account; opening one shows everything it owns and
a **Delete user** action. Delete purges the user's DB rows (FK cascade), on-disk
`data/users/{id}/`, the S3 subtree (S3 mode), and — when configured — the
Keycloak account.

The API has no Keycloak admin credentials by default, so the Keycloak step
**no-ops** (the delete report says `keycloak account not removed: not
configured`); all Mate-side data is still purged. To let a delete also remove
the Keycloak account, provision a confidential service-account client:

```bash
# On the VM, against the running Keycloak (serves under /auth in prod):
KC_SERVER=http://localhost:8080/auth ./infra/keycloak/configure-admin-client.sh
```

It creates `flows-funds-admin` (service account, `client_credentials`, no
browser flow, `fullScopeAllowed=false`), grants its service account **only**
`realm-management:manage-users`, and prints four env vars. The prod overlay already
sets the URL, realm and client id, so only the secret goes into `.env` (it is
powerful — `.env` only, never git). Then recreate the api container (`restart` does
**not** re-read `.env`):

```bash
KEYCLOAK_ADMIN_CLIENT_SECRET=<printed secret>   # in .env
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d api
```

Notes: Admin → Users refuses to delete your own account. An administrator can do it
under Settings → Privacy, which reminds them to leave another administrator behind. For a **WWU-brokered**
user, deleting the Keycloak account is clean but not a permanent ban — a later
university login mints a **new** `sub` = a fresh empty account.

## Keycloak admin console (SSH tunnel only)

Caddy answers 404 for `/auth/admin*` and `/auth/realms/master*` unless the
request enters through the VM's own loopback (`@kcAdminPublic` in
`infra/caddy/Caddyfile`). The admin login controls every account, so it is not
exposed to password guessing from outside. The app is unaffected: the API and the
`keycloak-config` job talk to `keycloak:8080` on the internal network.

To open the console from your laptop:

```bash
# Terminal 1 – forward a local port to the VM's :443 (leave it running; with -N
# it prints nothing after the password, that is the open tunnel)
ssh -p "$DEPLOY_PORT" -N -L 8443:127.0.0.1:443 "$DEPLOY_USER@$DEPLOY_HOST"
```

If SSH answers `Too many authentication failures`, your agent offered several
keys before the password prompt; add
`-o PubkeyAuthentication=no -o PreferredAuthentications=password`. Repeated
failures get your address banned for an hour by fail2ban on the VM
(`sudo fail2ban-client set sshd unbanip <ip>` from an open session).

```bash
# Terminal 2 (macOS) – a separate Chrome window that sends the site's hostname
# through the tunnel, so Keycloak's redirects keep working
open -na "Google Chrome" --args --user-data-dir=/tmp/mate-kc-admin \
  --host-resolver-rules="MAP mate.uni-muenster.de 127.0.0.1:8443" \
  "https://mate.uni-muenster.de/auth/admin/"
```

The console opens in that new window (verified 2026-11-18). If the VM's
certificate does not match the hostname, the browser warns once; that hop is your
own SSH tunnel. Close the window and stop the `ssh` command when done.

Check from the VM that the block and the tunnel path both work:

```bash
curl -s -o /dev/null -w 'public:  %{http_code} (want 404)\n' https://mate.uni-muenster.de/auth/realms/master
curl -sk -o /dev/null -w 'loopback: %{http_code} (want 200)\n' --resolve mate.uni-muenster.de:443:127.0.0.1 https://mate.uni-muenster.de/auth/realms/master
```

If `loopback` is also 404, the Docker network's gateway is outside
`172.16.0.0/12`: read it with
`docker network inspect mate_default -f '{{(index .IPAM.Config 0).Gateway}}'` and
put that address into the `not remote_ip` line.

## Backup

`scripts/backup.sh` takes one encrypted [restic](https://restic.net) snapshot a night: both
PostgreSQL databases, `data/` (event logs, results, datasets, uploaded modules), files added to
`modules/` at runtime (the cv4cdd model, Ocelescope plugins) and `.env`. Left out is what the
platform rebuilds (`.venv`, `uv-python`, `duckdb-tmp`, …) and the web sessions.

The set is from one moment: `data/` is uploaded while the platform runs, then the api is
paused for some seconds, both databases are dumped and what changed in `data/` is uploaded.
Jobs go on afterwards. If that takes longer than two minutes the backup fails instead of
blocking the platform (`BACKUP_MAX_FREEZE_SECONDS`).

**Setup**, once (§2 already ran the installer):

1. Choose a place **off this machine** that restic can write to (SFTP, S3, REST server) and set
   `RESTIC_REPOSITORY` in `/etc/mate/ops.env`; [`infra/ops.env.example`](../infra/ops.env.example)
   explains every setting. The backup holds personal data, so the place has to be covered by
   the instance's data protection documentation.
2. Copy `/etc/mate/restic-password` into the team's password store. **Without it no backup can
   be read.**
3. `sudo ./infra/install-ops.sh` switches the timer on (03:17, caught up after downtime).
4. `sudo systemctl start mate-backup && journalctl -u mate-backup -n 20` takes the first one.
5. Remove the older `scripts/backup-db.sh` from `crontab -e`, if it is there. It covers the
   databases only and keeps them on the same disk.

**Retention:** 14 daily and 8 weekly snapshots, so nothing is older than about 8 weeks. The
usage data has a retention of 90 days; keep backups shorter than that.

**You are told** when a backup fails and when the last good one is older than 26 hours
([Monitoring](#monitoring)). `BACKUP_PING_URL` also reports each run to a check service.

With the S3 backend (§4c) the bucket holds the event logs and `data/` only a part of them: the
bucket then needs its own versioning or copy.

## Restore

```bash
sudo scripts/backup.sh list                       # snapshots
sudo scripts/restore.sh                           # the newest
sudo scripts/restore.sh --snapshot <id> --replace # a certain one, over existing data
```

On a **new machine**: clone the repository (§1), install Docker, restic and jq, write
`/etc/mate/ops.env` (target) and `/etc/mate/restic-password` (from the password store), run
`restore.sh`. It brings `.env` back too; correct `TLS_CERT_DIR` and `MATE_UID` there if they
differ. Then `sudo ./infra/install-ops.sh`. Do not run the bootstrap before: it would invent
new passwords.

The script downloads and verifies the snapshot, loads both databases next to the live ones,
compares every table with its dump, and only then stops the platform's use of the old ones and
swaps. What was there stays as `data.before-restore-<time>` and as the databases `mate_old` and
`keycloak_old`; delete the folder when you have checked the result. Without `--replace` it
refuses an instance that holds data.

**Accounts deleted since that backup** are deleted again at the start, with their files and their
Keycloak account (log: `user_deletion.repeated`; a warning there names what to remove by hand).
Only deletions after the last backup of a machine that is lost are unknown: at most a day. To
bring an account back on purpose: `--no-start`, remove its line from
`data/deleted-accounts.txt`, then `$DC up -d`.

**Restore drill.** CI restores a backup on a clean stack for every change to these files and to
the migrations (`scripts/ci/backup_drill.py`, `make ci-ops-docker`) and compares every row and
every file. That does not test *your* target and password: twice a year, restore the newest
snapshot on another machine.

## Monitoring

`scripts/monitor.sh` runs every five minutes (systemd timer `mate-monitor`) and sends one line
to `ALERT_WEBHOOK_URL` (Mattermost, Slack, Teams, Rocket.Chat, ntfy) when a problem starts,
once a day while it lasts, and when it is over:

| Check | Alert |
| --- | --- |
| Platform | `/health/ready` fails twice in a row |
| Containers | one is not running or unhealthy |
| Database | does not answer |
| Jobs | 5 failed within an hour (types only, no titles) |
| Disk | 80 % full |
| Certificate | the one Caddy serves ends within 14 days |
| Backup | it failed, was killed (the api is resumed then), or the last good one is older than 26 hours |

Limits and addresses are in `/etc/mate/ops.env`. Try it: `sudo scripts/monitor.sh test`; the
current state: `sudo scripts/monitor.sh status`.

It cannot report that the machine itself is gone. For that, `MONITOR_PING_URL` is called after
every run: a check service raises the alarm when the calls stop.

There is no error tracker (Sentry or similar): error reports carry pieces of the data that
caused them, and the logs hold the same information.

## Troubleshooting

| Symptom | Likely cause |
| --- | --- |
| Compose stops with `required variable … is missing a value` | It is missing in `.env` (§4); every command with the prod overlay needs it. |
| `preflight` exits with an error and nothing starts | A secret is a public default or too short, or `modules/` belongs to another user: `$DC logs preflight` names it (§4). |
| `password authentication failed for user "mate"` in the api log | `.env` was changed, the database was not: [Rotating a database password](#rotating-a-database-password). |
| `/health` answers, `/health/ready` says `not_ready` | `$DC logs api \| grep readiness` names the check: `database`, `disk` (less than `READINESS_MIN_FREE_MB`, 1024), `jobs` or `signing_keys` (Keycloak). |
| A large upload stops with `413` | Over the proxy's limit (§4a, `infra/caddy/Caddyfile`). |
| Every API call 401s after login | `KEYCLOAK_JWKS_URL` missing the `/auth` prefix, or `KEYCLOAK_ISSUER` ≠ the issuer Keycloak actually mints (check §6 step 3). |
| Redirect loop / "invalid redirect_uri" at login | Prod `redirectUris`/`webOrigins` not added to the realm (§2), or realm imported before the edit. |
| Safari (not Chrome) loops between the app and `/login` after a successful login | `SESSION_STORE_DIR` unset on the web service → the full Keycloak token rides in the session cookie, chunks past 4KB, and Safari drops/evicts a chunk so `auth()` can't decode it. The prod overlay sets `SESSION_STORE_DIR: /app/sessions` + the `./data/web-sessions` volume; check both are there, so the cookie holds only an opaque id. |
| Login page styled wrong / 404 on `/auth/...` assets | `KC_HTTP_RELATIVE_PATH` and the Caddy `/auth/*` route out of sync. |
| Live jobs/AI never update, page otherwise fine | SSE (`text/event-stream`) buffered by the uni proxy (§6 step 5). |
| `tls` cert errors on proxy start | Mounted only `live/` instead of all of `/etc/letsencrypt` – the symlinks into `archive/` break. |
| MCP client gets 401 at `/mcp` | Token missing/revoked/expired. PAT: must be `mate_pat_…` (Settings → API & MCP). OAuth: JWT lacks the `flows-funds-api` audience – the `mate-mcp` client is missing its audience mapper (re-run `configure-mcp-client.sh`). |
| MCP endpoint 404s | `MCP_ENABLED` never reached the api container (edit `.env` then `$DC up -d api` – `restart` keeps old env), or the Caddy `/mcp` matchers are missing (`$DC up -d --force-recreate proxy`). |
| MCP 403 "Origin not allowed" | Browser-based MCP client on an origin outside CORS + `API_BASE_URL` (DNS-rebinding guard); non-browser clients are unaffected. |
| MCP write tool missing or refuses | Read-only mode (boot `MCP_READ_ONLY` unregisters write tools; the live admin toggle makes them refuse), toolset not in `MCP_TOOLSETS`, or the token lacks the write scope. |
