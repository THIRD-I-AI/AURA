# AURA for a security or platform review

For people who decide whether AURA may run in their company. Most statements name the file where you can check
them. What AURA does is in the [README](README.md), how it is built in [ARCHITECTURE.md](ARCHITECTURE.md), how to
install it and what has been tested in [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

- [What is missing](#what-is-missing)
- [Signing in](#signing-in)
- [Keeping organisations apart](#keeping-organisations-apart)
- [What is recorded](#what-is-recorded)
- [Signatures](#signatures)
- [What leaves your network](#what-leaves-your-network)
- [Limits on queries and generated code](#limits-on-queries-and-generated-code)
- [Backups](#backups)
- [Production Deployment Checklist](#production-deployment-checklist)
- [Short questions](#short-questions)

---

## What is missing

Read this first. For many companies it settles the question.

- **No certification.** AURA has no SOC 2, ISO 27001, HIPAA or PCI DSS certification, and there is no report of an
  outside penetration test.
- **One copy of the gateway.** Running audits, streams, shared sessions and half-finished sign-ins live in its
  memory, so it must run as one process. There is no failover and no second region, and a restart ends what was
  running. The Helm chart does not follow this yet: it starts several.
- **Not every table knows whose data it holds.** The README lists which do, and advises against serving several
  organisations from one install until the others do as well: [Tenancy](README.md#tenancy-exactly-what-is-scoped).
- **Nobody can be signed out at once.** A sign-in token works until it runs out, up to 30 minutes, even if the
  account is deleted. After a single sign-on the app renews it for up to 12 hours without asking your identity
  provider again.
- **AURA does not encrypt what it stores**, except the logins of database connections that people save. Uploads,
  results and the databases are ordinary files and tables. Encrypt the disk.
- **No licence file.** Until there is one, the code can be read here but nobody else has permission to use it.
- **Open alerts for outdated packages.** GitHub lists some; in December 2026 all were in the frontend. Ask for the
  current list.
- **No service level and no support contract** are offered here.

---

## Signing in

- **Accounts.** Email and password, stored as a bcrypt hash (`shared/password.py`), or your own identity provider
  over OpenID Connect: Entra ID, Okta, Google, Auth0, Keycloak (`shared/oidc.py`).
- **Who may sign up.** Anyone who can reach the page, into an organisation of their own.
  `AURA_ALLOW_SELF_REGISTRATION=false` closes that.
- **Sessions.** A token lasts 30 minutes and the app renews it for up to 12 hours (`AURA_SESSION_MAX_HOURS`). For
  accounts with a password each renewal reads the account again, so a new role takes effect within 30 minutes.
- **Roles.** `user`, `auditor` and `admin`. An auditor or admin signs decisions on audit findings. An admin also
  revokes signing keys, opens the scheduler and sees numbers for the whole install. Everything else, including the
  approval of a repair, is open to every member of the organisation. No screen gives out a role: everybody starts as
  `user`, and you change the column `role` of the table `users` yourself. After a single sign-on it stays `user`.
- **Rate limits.** 100 requests a minute for each address, and 10 for signing in (`shared/rate_limit.py`).

## Keeping organisations apart

The organisation comes from the signed token, never from a header or the request's body. Uploads and the files
AURA writes are in a folder for each organisation, and rows carry its id. UASR adds the id to the name of every
source, so one organisation's batches are never compared with another's (`uasr/tenancy.py`). The gaps are listed
under [What is missing](#what-is-missing).

This works only with `AURA_JWT_ENABLED=true`. Without it everybody shares one workspace, which is why production
refuses to start that way.

---

## What is recorded

| Record | What it holds | How a change shows |
|---|---|---|
| **Request trail**, a file for each day in `AURA_AUDIT_DIR` (`shared/audit_log.py`) | Every request: method, path, account, result. Every answer of an AI model **with its prompt**, each up to 16 KB. Findings of financial audits | Each line contains the hash of the line before |
| **Audit ledger**, in the database (`shared/audit_ledger.py`) | Audits of people's own files, financial audits, decisions on their findings, and every receipt of UASR | A chain for each organisation and a hash over all of it |
| **Certificates and receipts** | One audit, or one batch that UASR checked. A receipt never contains a cell value | Signed with ED25519 |

- **Protect the trail like the data itself.** Prompts contain example rows, and audit findings contain amounts and
  names.
- **A chain shows a change; it does not prevent one.** Someone who can write to the disk can rebuild all of it.
  Keep the signed value of each day, `GET /api/v1/counterfactual/audit/sth`, somewhere else: after such a change it
  no longer matches.
- Not in the trail: health checks, requests refused by the rate limit, and calls to an AI model that failed.
- **A full disk stops the trail, not AURA.** The next line that can be written says how many are missing.
- In the Healing Queue, a decision on a proposed change of unit goes into the ledger, and an approval counts only once it
  is there. A decision on any other repair is stored with the person's name, but is neither signed nor in the ledger.

## Signatures

Anyone can check a certificate at `/verify/<hash>` without an account, or on their own with the public key from
`GET /api/v1/counterfactual/jwks`.

- A signature shows that this install issued the document and that nobody changed it since. It does not show that
  the data was right.
- **The certificate key** is `AURA_SIGNING_PRIVATE_KEY_HEX`, or a file the gateway makes once in
  `AURA_SIGNING_KEY_DIR`. Keep it: with another key this install no longer confirms earlier certificates.
- An admin can revoke the key (`POST /api/v1/counterfactual/admin/revoke-key`). It then signs nothing more, and a
  new key does not either until you delete `revoked_kids.json` in `AURA_SIGNING_KEY_DIR`.
- If signing fails, the document says `unsigned`.
- **UASR's receipts** have keys of their own in `AURA_RECEIPT_KEY_DIR`. `python -m uasr.rotate_receipt_key` changes
  the key; earlier receipts still verify (`shared/receipt_keys.py`).

---

## What leaves your network

Nothing in this table happens unless you or your users set it up. On the public live site an AI provider is set.

| What | Where to | When |
|---|---|---|
| Questions, names of files, tables and columns, example rows, and the first rows of an answer | Groq, Gemini or OpenAI, whichever key you set | Chat; a pipeline or an ETL job described in a sentence; `POST /api/v1/execute/query`, which adds an explanation |
| The name and the first five rows of a CSV file that has no line with column names | The same | AURA reads the file and asks for names |
| Estimates, test results and column names of a causal audit | The same | An audit's critic. If no model answers, the certificate says that it was skipped |
| Events of an organisation | Web addresses its users enter under Webhooks | An event they chose |
| Results of a stream | The Kafka server, database or web address the pipeline names | The pipeline runs |
| Uploaded files | The S3 bucket you name | `AURA_STORAGE_BACKEND=s3` |
| A copy of the databases, keys, uploads and records | The S3 bucket you name | You set up `backup.sh` with `AURA_S3_BACKUP_BUCKET` |
| Error reports | Sentry | `AURA_SENTRY_DSN`, or `VITE_SENTRY_DSN` for the browser |
| Duration and path of requests | A collector for OpenTelemetry | `AURA_OTLP_ENDPOINT` |
| Name and error of a scheduled job that failed | Email, Slack or a web address | `SMTP_HOST`, `SLACK_WEBHOOK_URL` or `ALERT_WEBHOOK_URL` for the scheduler service |

- **To rule out AI providers,** set `AURA_DEPLOYMENT_PROFILE=onprem`. AURA then refuses to start with a key for one.
  A model of your own is still allowed: leave `OLLAMA_BASE_URL`, `OPENAI_BASE_URL` and `AURA_LLM_BASE_URL` unset, or
  point them at your own machine.
- **UASR calls no AI model.** It checks and repairs with rules and statistics only, and a test fails the build if it
  gains a way to call one (`tests/test_uasr_no_external_ai.py`).
- **Private addresses are refused** for database connections and webhooks, so that nobody can use AURA to look around in
  your network (`shared/ssrf.py`). For a webhook this is checked when it is saved, not again at each delivery. To read
  a database inside your network, set `AURA_CONNECTORS_ALLOW_PRIVATE_HOSTS=true`. Every signed-in user can then make
  AURA connect to any address there.
- **The pages load nothing from other sites.** Fonts and scripts are part of the build.

### If the pages and the gateway have different addresses

The pages may only call their own address: `connect-src 'self'` in `frontend/index.html`. For a gateway or a Sentry
server elsewhere, add its address there and set `VITE_API_URL` before you build the frontend, and put the address of
the pages into `CORS_ALLOWED_ORIGINS`.

## Limits on queries and generated code

- **SQL over uploaded files,** written by a person or a model, runs in DuckDB with no access to files, the network or
  its own settings (`shared/duckdb_factory.py`). It sees the tables loaded for that organisation.
- **SQL for a database you connected** runs there, with the rights of the login you enter. Give AURA one that may only
  read.
- **The calculation that checks an answer** is one pandas expression over that data. Code that imports, opens files or
  builds huge results is refused, it runs in a process of its own on Linux, and it is stopped after 10 seconds
  (`agents/dpc_verifier.py`).
- **Code UASR proposes** comes from templates in the repository, never from a model, and waits for a person.
- **Personal values** are replaced in the screens of the financial audit (`shared/pii_masking.py`), by column name
  and by the pattern of emails, card and social security numbers. The rest of the app shows data as it is.

---

## Backups

The live server copies its databases, keys, uploads and records to S3 every night (`deploy/aws-free-tier/backup.sh`),
and `/health` says when the last good copy is too old. `restore-drill.sh` in the same folder restores a copy on a
machine made for that and checks it. An install of your own needs its own job: see
[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

## Production Deployment Checklist

With `ENVIRONMENT=production` the services refuse to start until rows 2 to 5 are right (`shared/config.py`).

| | What to set | If you don't |
|---|---|---|
| 1 | `ENVIRONMENT=production` | Rows 2 to 5 are not enforced |
| 2 | `AURA_JWT_ENABLED=true` and `AURA_AUTH_MODE=password` | It does not start |
| 3 | `SECRET_KEY`: long, random, only for this install | It does not start with the built-in one |
| 4 | `AURA_AUDIT_ENABLED=true`, with `AURA_AUDIT_DIR` on a disk that is kept | It does not start |
| 5 | `CORS_ALLOWED_ORIGINS`: the `https://` address of the pages, or empty if the gateway has the same one | It does not start |
| 6 | `AURA_CREDENTIAL_ENCRYPTION_KEY` | Nobody can save a database connection |
| 7 | The signing key, on a disk that is kept and backed up | Earlier certificates no longer verify after a new install |
| 8 | `AURA_PII_TOKEN_KEY` | Personal values in financial audits read `[REDACTED]` instead of a stable token |
| 9 | HTTPS in front | Passwords and tokens cross the network readable |
| 10 | An encrypted disk, a nightly backup, and one restore that you tried | See above |
| 11 | An AI key, Ollama, or neither | Without a model, chat does not work and only simple sentences become a pipeline; the rest works |
| 12 | `AURA_CONNECTORS_ALLOW_PRIVATE_HOSTS=true`, if your databases are inside your network | They are refused |
| 13 | `AURA_TRUST_FORWARDED_FOR=true`, if the gateway stands behind a proxy | All users share one rate limit |

---

## Short questions

**What if the AI provider is down?** The next one you set up is asked: Groq, Gemini, Ollama, OpenAI
(`shared/llm_provider.py`). With none left, chat says so. Pipelines, repairs and audits do not need one.

**What happens when I change a key?**

| Key | What a change does |
|---|---|
| `SECRET_KEY` | Everybody signs in again |
| `AURA_CREDENTIAL_ENCRYPTION_KEY` | Saved database logins become unreadable and have to be entered again |
| `AURA_SIGNING_PRIVATE_KEY_HEX` | This install no longer confirms earlier certificates |
| `AURA_PII_TOKEN_KEY` | The same person gets a different token from then on |
| UASR's receipt key | Nothing is lost; earlier receipts still verify |

**What does it need?** The live site runs on a server with 2 GB of memory and 20 GB of disk. Nobody has measured how
many users or how much data that carries, so test with your own.

**Is it safe to let it repair data?** It changes a value only when the batch itself proves the repair, or when
somebody in your organisation approved exactly that repair for that source. It holds the rest. The README has the
rules and how often it is right:
[Self-healing](README.md#self-healing-what-is-and-is-not-automatic).

**How do I report a security problem?** With
[Report a vulnerability](https://github.com/THIRD-I-AI/AURA/security/advisories/new) on GitHub. Only the maintainers
see it.
