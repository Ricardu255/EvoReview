English | [**简体中文**](docs/README.zh-CN.md) | [Documentation](docs/INDEX.md)

# EvoReview · Agentic Code Review & Self-Evolution Platform

> EvoReview combines multi-agent code review with prompt and Skill self-evolution. It reviews unified diffs, emits structured findings, and filters unsupported claims with deterministic evidence gates.

**Naming:** EvoReview is the product name. The Python package remains `evoagent`, and environment variables keep the `EVOAGENT_*` prefix for compatibility.

<p align="center">
  <img src="docs/assets/ui-overview.png" alt="EvoReview paper-ledger web console overview">
</p>
<p align="center"><em>The paper-ledger web console: overview, task reports, Skills, evolution, and tenant administration.</em></p>

- Reviews unified diffs and emits structured findings, fix suggestions, and test recommendations
- GitHub `pull_request` webhook (`opened`, `reopened`, `synchronize`)
- `agentic` mode: collaborative Lead, Security, Correctness/Reliability, and Critic agents
- SQLite persistence for task state, execution records, and final reports
- JSON API and Markdown reports
- HMAC-SHA256 webhook signature verification and optional GitHub PR comment write-back, with opt-in inline review comments and Check Runs
- Web console, task dashboard, and Prometheus metrics
- Normal tasks use five base LLM calls (2 Lead, 1 per worker, 1 Critic); each worker may take at most one read-only tool step, for up to seven calls when tools are used. High-risk tasks allow at most one worker rework round
- Closed-loop auto-fix via LLM unified patch, AST/CST transforms, isolated-copy before/after test comparison, and Draft-PR-only delivery
- PostgreSQL and Redis for production deployments
- Failure-case feedback loop, prompt evaluation, and version activation/rollback
- Self-built agent runtime with persistent checkpoints, execution budgets, and task resume
- Agent Loop with a Tool Registry, parameter Schema validation, and structured Observations
- Tenant/repository-isolated memory backed by confirmed feedback, with retrieval and expiry cleanup
- Redis Streams ACK, worker leases, exponential-backoff retries, and a dead-letter queue
- Idempotent webhook delivery, replay time window, and comment upsert
- User login, RBAC, tenant/repository isolation, and an immutable admin audit log
- Dynamic Skill manifest validation and tool allowlists (Skills run in-process; there is no signature check or process-level sandbox)
- Post-fix compile/test gating, canary rollout, and shadow traffic
- OpenTelemetry traces, Prometheus metrics, and persistent alerts with optional webhook delivery

## Project Boundary

EvoReview owns the review product: multi-agent orchestration, repository tools, evidence gates, and prompt/Skill evolution. Version-level evaluation and cross-project release gating are handled by Assay; EvoReview keeps the raw `ExecutionLedger` and can export it when needed.

## Table of Contents

- [Project Boundary](#project-boundary)
- [Quick Start](#quick-start)
- [Continuous Integration](#continuous-integration)
- [Model Configuration](#model-configuration)
- [GitHub Webhook](#github-webhook)
- [API](#api)
- [Isolation and Task Recovery](#isolation-and-task-recovery)
- [Architecture](#architecture)
- [Skills: Purpose and Authoring](#skills-purpose-and-authoring)

## Quick Start

The project targets Python 3.11. Install the pinned runtime dependencies and configure a local administrator in the same PowerShell window:

```powershell
python -m pip install -r requirements.txt

$bytes = New-Object byte[] 32
[Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
$env:EVOAGENT_AUTH_REQUIRED = 'true'
$env:EVOAGENT_AUTH_SECRET = [Convert]::ToBase64String($bytes)
$env:EVOAGENT_BOOTSTRAP_ADMIN_USERNAME = 'admin'
$env:EVOAGENT_BOOTSTRAP_ADMIN_PASSWORD = '<replace with a password of at least 10 characters>'

python -m evoagent
```

Do not use the sample placeholders as real passwords or secrets. Environment variables only apply to the current PowerShell window and its child processes; after changing configuration, stop and restart EvoReview. `python -m evoagent --check` validates the configuration without binding the port, and `--version` prints the package version. The service can start and serve health checks without a configured model, but a model must be configured (see [Model Configuration](#model-configuration)) before submitting reviews.

The bootstrap administrator is created only when the username does not already exist; restarting will not overwrite the password of an existing admin user.

The service listens on `127.0.0.1:8080` by default. After startup, open `http://127.0.0.1:8080/`; the frontend shows a login layer once a business API returns unauthorized. Login state is kept in the browser's `localStorage`; to log in again, sign out or clear site data.

API calls require a login and a Bearer token:

```powershell
$session = Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8080/v1/auth/login `
  -ContentType 'application/json' `
  -Body (@{username='admin'; password='<your-password>'} | ConvertTo-Json)
$headers = @{Authorization="Bearer $($session.access_token)"}
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8080/v1/reviews `
  -Headers $headers `
  -ContentType 'application/json' `
  -Body (@{
    repository = 'demo/api'
    pull_request = 12
    mode = 'agentic'
    diff = "diff --git a/app.py b/app.py`n--- a/app.py`n+++ b/app.py`n@@ -1 +1,2 @@`n+password = 'secret'`n+eval(user_input)"
  } | ConvertTo-Json)
```

Query a task:

```powershell
Invoke-RestMethod -Headers $headers http://127.0.0.1:8080/v1/tasks/<task-id>
Invoke-WebRequest -Headers $headers http://127.0.0.1:8080/v1/tasks/<task-id>/report
```

Run the tests:

```powershell
python -m unittest discover -s tests -v
```

## Continuous Integration

Pushes to `main` and `codex/**`, plus all pull requests, run the full test suite on Python 3.9 and 3.11:

1. **pytest** — the full suite with real PostgreSQL 16 and Redis 7 services, including both store contracts and long-running queue delivery. Dataset-dependent tests skip when local corpora are absent. Pushes to `main`, `codex/**`, `evoreview-main`, and pull requests run these checks.
2. **docker** — builds the image, starts a container with authentication enabled, waits for `/health`, logs in, and verifies that the bundled Agent Skills are present in `/api/skills`.

Locally, set `EVOAGENT_TEST_DATABASE_URL` and `EVOAGENT_TEST_REDIS_URL` to enable service integration tests. PostgreSQL tests create and remove isolated test schemas; Redis tests use unique stream names.

### PR evaluation labels

Run `python scripts/run_real_pr_benchmark.py cases.jsonl` to check a dataset before running reviewers. Each real PR needs a human-reviewed list of `expected_findings`. Each finding must include a JSON boolean `should_comment`. Nonempty lists may specify `"label_status": "labeled"` or omit the status.

| Real PR input | Report count | Effect of a prediction |
| --- | --- | --- |
| At least one finding with `"should_comment": true` | `risk_cases` | Match against actionable findings |
| All findings explicitly marked `false` | `no_comment_cases` | Count as a false positive |
| Empty list with `"label_status": "confirmed_clean"` | `clean_cases` | Count as a false positive and reduce clean accuracy |
| Empty list with omitted status or `"label_status": "unlabeled"` | `unlabeled_cases` | Keep execution and usage for diagnostics only |

Only set `confirmed_clean` after human review. The GitHub importer rejects pending rows. Production detection requires complete labels and at least one risk case in each of validation and holdout. Training can contain only negatives. The default minimum of 300 PRs, real provenance and repository isolation still apply.

Offline fixtures and generated controlled or mutation corpora keep their predefined clean examples. The prompt evolution proof rejects pending rows before writing its database. It preserves `should_comment` and uses only actionable labels for missed-issue feedback. Prompt and Skill replay report clean and no-comment accuracy separately. Their combined fraction of silent reviews contributes the negative component of the score. Deferred reports retain sample counts even when the reviewer did not run.

### Reading replay metrics

PR labels and new replay labels need a valid `rule_id` or `cwe`. Omit unused fields. Empty, malformed or contradictory values are rejected. Different catalog rules stay distinct even if they share a CWE. A CWE-only label can match a reviewer with that category. Alias families apply only to normalized scoring.

Only historical prompt and Skill replay accepts labels with both fields absent. Its overall detection score includes these location matches for continuity. Reports separate `location_only_expected`, `location_only_hits` and `identity_hits`. Only identity-bearing high or critical labels support high-risk recall. A prediction must match the identity and reach the labeled level. Lower predictions still count toward ordinary recall.

For matched findings, `severity_accuracy` requires an exact level. `severity_threshold_rate` measures reaching or exceeding the target. A legacy `min_severity` alone supports only the threshold metric. The replay score uses that threshold rate. Earlier reports used different definitions for replay severity and PR high-risk recall. Re-evaluate both versions before comparing them.

An executed review that returns no predictions can still miss a labeled risk. It has zero recall and F1, with undefined precision. F1 uses `2TP / (2TP + FP + FN)`. Missing denominators are `null` in JSON and `N/A` in text. A clean PR without predictions contributes to clean accuracy. It provides no evidence of detection.

Failed executions remain in the case count and execution rate. Only successfully evaluated, labeled rows contribute to detection quality. Check `execution_failures` alongside the metrics. Any execution failure blocks production claims and promotion. The end-to-end repair rate still covers all risk PRs, and the safe-fix denominator still includes every attempted repair.

Paired quality comparisons use the same successful cases on both sides and count only defined bootstrap draws. A required F1 or repair gate needs measurements. Optional comparisons without baseline support are marked as skipped. Losing a previously measured protected rate blocks promotion.

## Model Configuration

Official DeepSeek API (billed per token):

```powershell
$env:EVOAGENT_LLM_PROVIDER = 'deepseek'
$env:EVOAGENT_DEEPSEEK_API_KEY = '<deepseek-api-key>'
python -m evoagent
```

Use the rate-limited, availability-varying free DeepSeek model through OpenRouter:

```powershell
$env:EVOAGENT_LLM_PROVIDER = 'openrouter-deepseek-free'
$env:EVOAGENT_OPENROUTER_API_KEY = '<openrouter-api-key>'
python -m evoagent
```

If the designated free DeepSeek model is retired, either change `EVOAGENT_LLM_MODEL` to another current `:free` model on OpenRouter, or set the provider to `openrouter-free` to let free routing pick an available model automatically.

Native Anthropic Messages API (no OpenAI compatibility layer):

```powershell
$env:EVOAGENT_LLM_PROVIDER = 'anthropic'
$env:EVOAGENT_ANTHROPIC_API_KEY = '<anthropic-api-key>'
# Optional: override the default model (claude-sonnet-5-5)
# $env:EVOAGENT_LLM_MODEL = '<claude-model-id>'
python -m evoagent
```

For any other OpenAI Chat Completions-compatible endpoint, use `custom`:

```powershell
$env:EVOAGENT_LLM_PROVIDER = 'custom'
$env:EVOAGENT_LLM_BASE_URL = 'https://example.com/v1'
$env:EVOAGENT_LLM_API_KEY = '<token>'
$env:EVOAGENT_LLM_MODEL = '<model-name>'
```

Secrets are read only from environment variables; never commit them to the repository.

On startup the project auto-loads `.env` from the project root and also supports `evoagent/.env`; system environment variables take precedence over `.env`. A recommended root `.env` (already ignored by `.gitignore`):

```env
EVOAGENT_LLM_PROVIDER=deepseek
EVOAGENT_DEEPSEEK_API_KEY=your-real-api-key
```

## GitHub Webhook

The project receives PR events through "GitHub repository webhook + public tunnel + fine-grained PAT"; creating or installing a GitHub App is not required:

```text
GitHub pull_request event
        │
        ▼
https://<public-domain>/webhooks/github
        │  public tunnel
        ▼
http://127.0.0.1:8080/webhooks/github
        │
        ▼
EvoReview creates an asynchronous review task
```

### 1. Configure EvoReview

Generate a webhook secret and, if needed, configure a GitHub fine-grained personal access token:

```powershell
$webhookBytes = New-Object byte[] 32
[Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($webhookBytes)
$env:EVOAGENT_GITHUB_WEBHOOK_SECRET = [Convert]::ToBase64String($webhookBytes)

# Required for private repos, PR comment write-back, or auto-fix; optional when reviewing public repos without write-back.
$env:EVOAGENT_GITHUB_TOKEN = '<GitHub fine-grained PAT>'

# Disabled by default. When true, update or create a PR comment after the review completes.
$env:EVOAGENT_AUTO_POST_REVIEW = 'true'

python -m evoagent
```

The webhook secret verifies the HMAC-SHA256 signature in the GitHub request header and must not be reused as the login `EVOAGENT_AUTH_SECRET`. Webhook requests carry no console Bearer token; `/webhooks/github` authenticates via signature rather than user login.

Grant the fine-grained PAT access only to the repositories you integrate with, with least-privilege permissions per feature:

- Read private-repo PR diffs: `Contents: Read`, `Pull requests: Read`;
- Write review comments: `Pull requests: Read and write`;
- Create auto-fix branches and commits: `Contents: Read and write`, `Pull requests: Read and write`.

When you only receive webhooks for public repos without comment write-back or auto-fix, no PAT is required. Secrets must be set before starting EvoReview, and the service must be restarted after changing them.

### 2. Establish a Public Tunnel

GitHub cannot reach `127.0.0.1`, so forward a public HTTPS URL to local `http://127.0.0.1:8080`. Use any installed tunnel tool, for example:

```powershell
# Cloudflare Quick Tunnel
cloudflared tunnel --url http://127.0.0.1:8080

# or ngrok
ngrok http 8080
```

The command prints a public HTTPS URL such as `https://example.trycloudflare.com` or `https://example.ngrok-free.app`. Keep both EvoReview and the tunnel process running. Temporary public URLs usually change when the tunnel restarts; when that happens, update the GitHub webhook Payload URL accordingly.

These quick tunnels expose both the console and the API on port 8080 to the public internet, so you must keep `EVOAGENT_AUTH_REQUIRED=true` with a strong admin password and a random `EVOAGENT_AUTH_SECRET`. For long-term deployment, use a reverse proxy to expose only `/webhooks/github` (and optionally `/health`) rather than exposing the entire console.

When the service sits behind a tunnel or reverse proxy, set `EVOAGENT_TRUSTED_PROXIES` to the proxy addresses (comma-separated IPs/CIDRs, for example `127.0.0.1` for a local cloudflared or ngrok process). Only then is `X-Forwarded-For` used to key login throttling by real client address; otherwise every request shares the proxy address and one attacker could exhaust the shared login limit. Because a proxied console is reachable from outside the loopback interface, startup validation rejects `EVOAGENT_TRUSTED_PROXIES` unless `EVOAGENT_AUTH_REQUIRED=true`; this closes the case where a tunnel exposes a loopback-bound service that never enabled authentication.

### 3. Add the Webhook in the GitHub Repository

In the target repository, go to **Settings → Webhooks → Add webhook** and fill in:

- **Payload URL**: `https://<public-domain>/webhooks/github`;
- **Content type**: `application/json`;
- **Secret**: exactly the same value as `EVOAGENT_GITHUB_WEBHOOK_SECRET`;
- **SSL verification**: keep enabled;
- **Which events would you like to trigger this webhook?**: choose **Let me select individual events** and check only **Pull requests**;
- **Active**: keep checked.

EvoReview handles the `opened`, `reopened`, and `synchronize` PR actions; other `pull_request` actions are accepted but ignored. The service downloads the diff from the payload's `diff_url` and creates an asynchronous review task.

### 4. Verify the Connection

First confirm both the local service and the public URL pass health checks:

```powershell
Invoke-RestMethod http://127.0.0.1:8080/health
Invoke-RestMethod https://<public-domain>/health
```

Then open a new PR, reopen a PR, or push a commit to a PR. In GitHub **Settings → Webhooks → Recent Deliveries** you should see `/webhooks/github` return `202`; the corresponding review task then appears in the console's task center. On failure, first check that the tunnel is still running, that the Payload URL contains `/webhooks/github`, that the secret matches, and that the PAT has permission on the target repository.

Results are stored only in the console by default. PR comments are written back only when `EVOAGENT_AUTO_POST_REVIEW=true`.

With the built-in GitHub client, services sharing one database reserve a summary creation per tenant and PR issue URL in the additive github_creations table. Existing marked comments remain updatable. New comments carry a second HTML marker for the specific attempt. Keep these markers intact. Upgrade all senders together. A rollback ignores these reservations and can create duplicates.

After a timeout, disconnect or ambiguous server error, retries look for the original marker before updating the comment. They do not issue a second create merely because a listing is empty. A definite rejection can release its own reservation. If the original write never happened (including a crash before POST), later deliveries can remain unconfirmed. Inspect the delivery audit and the corresponding row with a null remote_id. Check the PR and retry delivery after visibility catches up. Before any manual release, stop senders and independently establish that no write is in flight or committed. Never delete reservations based only on age. Existing duplicates are not removed. Custom clients implementing only upsert_comment retain their own delivery semantics.

Set `EVOAGENT_INLINE_REVIEW_COMMENTS=true` to additionally post each accepted finding as a GitHub inline review comment on its changed line. This requires `Pull requests: Read and write`; inline delivery is best-effort and a failure does not affect the summary comment or the review result.

Set `EVOAGENT_AUTO_POST_CHECKS=true` to publish a completed `EvoReview` Check Run for the reviewed commit. High-risk findings produce `failure`, other findings `neutral`, and a clean review `success`. Check Runs require a GitHub App with `Checks: write`; a PAT generally cannot create them. Check delivery is also best-effort.

With the built-in client, inline reviews and Check Runs use separate reservations per tenant, repository, PR and commit. When a PR or commit is unavailable, the reservation is limited to the task. New reviews carry an HTML marker and target the reviewed commit when known. New checks carry an external_id. These identifiers support lookup on redelivery. They do not make GitHub POST requests idempotent.

If a receipt is lost, redeliver the stored report. The service looks for the marked review or check before recording success. It reuses a submitted review and updates the recovered check. An empty or unavailable list leaves the affected operation unconfirmed under the same manual recovery rules as the summary. Inspect the comment.inline_failed and check_run.failed audit events separately. The delivered flag covers only the summary. Existing delivery flags and IDs are respected. Legacy writes without identifiers cannot be reconciled automatically.

Auto-fix only covers rules that are deterministically safe, such as debug output, `shell=True`, and hardcoded Python credentials; results are always committed to a new `evoagent/fix-pr-*` branch and never modify the source branch directly. Without `EVOAGENT_REPAIR_TEST_COMMAND` the fix pipeline stops after static checks and returns a suggestion only — no commit is published and no "tests passed" claim is made.

`EVOAGENT_REPAIR_TEST_COMMAND` runs inside an extracted copy of the PR's source repository (which may be an attacker-controlled fork) with a restricted environment but without network or container isolation. Configure it only for repositories you trust, or run EvoReview in a disposable environment. Set `EVOAGENT_TEST_EXECUTION_ALLOW_UNTRUSTED=false` to keep the command configured but stop executing repository tests; compilation checks still run. The same switch applies to the agent's `run_repository_checks(kind="tests")` tool; `kind="compile"` remains available.

## API

| Method | Path | Description |
|---|---|---|
| `GET` | `/health` | Unauthenticated liveness check (status only) |
| `GET` | `/openapi.json` | Machine-readable OpenAPI 3.0 contract for the public API |
| `GET` | `/health/detail` | Deployment details; requires the `read` permission |
| `POST` | `/v1/auth/login` | Log in and obtain a short-lived tenant-bound Bearer token |
| `POST` | `/v1/auth/token` | Issue a long-lived tenant-bound Bearer token for yourself; platform administrators may issue one for another user |
| `POST` | `/v1/reviews` | Create a synchronous review task |
| `POST` | `/v1/reviews?async=true` | Create an asynchronous review task |
| `GET` | `/v1/tasks/{id}` | Get status, execution record, and report |
| `GET` | `/v1/tasks/{id}/report` | Get the Markdown report |
| `GET` | `/v1/tasks/{id}/sarif` | Get the report as SARIF 2.1.0 |
| `GET` | `/v1/tasks/{id}/feedback` | Get feedback history for a completed task |
| `POST` | `/v1/tasks/{id}/fix` | Create an auto-fix branch and commit |
| `POST` | `/v1/tasks/{id}/feedback` | Feed back false positives, missed findings, or bad fixes |
| `POST` | `/v1/tasks/{id}/cancel` | Request task cancellation |
| `POST` | `/v1/tasks/{id}/resume` | Resume a task from its latest checkpoint |
| `POST` | `/v1/tasks/{id}/comment` | Re-post the stored review comment after a GitHub outage |
| `GET/POST/DELETE` | `/v1/repository-grants` | List, grant, or revoke tenant repository access |
| `GET/POST` | `/v1/users` | List tenant users or create/update a tenant membership |
| `GET/POST` | `/v1/tenants` | List or create tenants (platform scope) |
| `GET/POST` | `/v1/tenant-quota` | Query or configure daily review, token and cost limits |
| `POST` | `/v1/platform/users/{username}/platform-admin` | Grant or revoke platform scope (platform scope) |
| `POST` | `/v1/users/{username}/password` | Reset a tenant user's password |
| `POST` | `/v1/users/{username}/active` | Enable or disable a tenant user |
| `POST` | `/webhooks/github` | Receive GitHub PR webhooks |
| `POST` | `/v1/skills/reload` | Dynamically reload Skills |
| `POST` | `/v1/evolution/auto` | Generate and evaluate a prompt version from failure cases |
| `POST` | `/v1/evolution/propose` | Evaluate a specified prompt candidate |
| `GET/POST` | `/v1/evaluation/cases` | Query or add versioned evaluation samples |
| `GET` | `/v1/evolution/status` | Query model and evaluation-gate readiness |
| `GET` | `/v1/evolution/runs` | Query persisted old-vs-new version evaluation runs |
| `GET` | `/v1/skills/{name}/versions` | List prompt versions for the tenant |
| `POST` | `/v1/skills/{name}/versions/{version}/activate` | Activate or roll back a version |
| `POST` | `/v1/skill-evolution/auto` | Generate, replay, and gate a Skill candidate from confirmed feedback |
| `POST` | `/v1/skill-evolution/propose` | Evaluate a given agent Skill `SKILL.md` artifact |
| `GET` | `/v1/skill-evolution/status?skill_name={name}` | Query Skill gate and active version |
| `GET` | `/v1/skill-evolution/runs` | Query Skill evolution runs and metrics |
| `GET` | `/v1/skill-evolution/{name}/versions` | Query the Skill artifact version chain |
| `POST` | `/v1/skill-evolution/{name}/versions/{version}/activate` | Activate or roll back a Skill artifact |
| `GET` | `/metrics` | Prometheus text metrics |
| `GET` | `/api/alerts` | Query tenant alerts |
| `POST` | `/api/alerts/{id}/resolve` | Resolve an open tenant alert |
| `GET` | `/api/audit` | Query tenant audit logs |
| `GET` | `/api/queue/dead-letters` | Query dead-letter tasks |
| `POST` | `/v1/queue/dead-letters/replay` | Replay a dead-letter task |
| `GET/POST` | `/api/deployments/llm-review`, `/v1/deployments/llm-review` | Query or configure canary/shadow rollout |

The `diff` in `POST /v1/reviews` defaults to a 1 MiB maximum; a single task defaults to at most 8 steps and 120 seconds. These can be tuned via environment variables; see `.env.example`. Markdown reports render at most `EVOAGENT_REPORT_MAX_FINDINGS` (50) findings and note how many were omitted; the JSON report keeps every finding.

### Retrying an asynchronous review

For `POST /v1/reviews?async=true`, send one `Idempotency-Key` header per logical request. Generate a fresh random value for each intentional review and reuse it after a lost response. Keys are case-sensitive and accept 1-128 ASCII letters, digits, dots, underscores, colons or hyphens. The scope is one tenant and authenticated user. With authentication disabled, all local clients share one identity.

- A new request returns `202` after queue submission. The task, input, key binding and daily review reservation commit together before the queue call.
- A matching retry returns `200` with `task_id`, current `state` and `replayed: true`. It consumes no additional review quota and does not submit a message. A `PENDING` response does not prove Redis received the original message. Inspect `/v1/tasks/{task_id}` before deciding how to proceed.
- Reusing a key with different review inputs returns `409`. Malformed or repeated keys return `400`. Request validation and access checks still apply.
- The binding lasts as long as the task, including after payload retention. The store keeps hashes of the scoped key and normalized request. Requests without a key, synchronous reviews and explicit resumes do not use this binding.

Upgrade all API instances before relying on this header. The SQLite and PostgreSQL stores create `review_requests` at startup. Existing tasks receive no key. During legacy tenant adoption, a conflicting key and its original task stay together in the old tenant. Rolling back to an earlier API leaves the table in place but stops honoring keys.

### Recovering interrupted Redis submissions

With Redis Streams, asynchronous reviews (with or without a request key) and explicit resumes commit a delivery intent with the task input and quota reservation. A crash after that commit can lead to execution even if the client never receives a 202. Use a request key for safe retries of new reviews. For a resume, check the original task before adding any more tokens.

A running service with a configured model and ready Redis coordination polls every second. After a 10-second grace period it can lease up to 16 due intents per poll. Each retry reuses the original task or resume ID, target and budget. A failed retry or another crash leaves the intent eligible again after 10 seconds. A successful enqueue or worker claim clears that round. A foreground submission error still follows the guarded failure path. Check task state before an explicit resume.

Delivery is at least once. A crash after XADD can leave duplicate stream entries. The queue and task store fence execution by round. This mechanism does not repair data lost by Redis after confirmation, guarantee exactly-once external comments, or scan historical pending tasks.

SQLite and PostgreSQL create an empty `review_outbox` and due-time index on upgrade. No intent is inferred for old tasks, synchronous requests, deferred webhook creation or shadow reviews. Upgrade all producers and workers against the same database and stream. Before rollback, stop intake and drain or reconcile outstanding rows. Older versions ignore this table, so outstanding intents may run on a later upgrade.

## Isolation and Task Recovery

Prompt versions, evaluation samples, evolution runs, and dead-letter operations are scoped to the authenticated tenant. Rows written before tenancy existed are adopted by `EVOAGENT_DEFAULT_TENANT_ID` on the first startup with a non-`default` value, and the `schema_meta` marker records what was moved. If the target tenant already owns the same unique key (for example the same repository grant), that legacy row is left in `default`, a warning lists it, and the next startup retries it after the collision is resolved.

The default batched engine runs review workers serially so they reserve tokens in a predictable order. When a review reaches `PAUSED_BUDGET`, open it in the task console to add tokens or cancel. The API accepts `POST /v1/tasks/{id}/resume` with `{"additional_tokens": 40000}` (1–1,000,000 tokens per top-up). Send `{}` to resume a failed or cancelled review without a top-up. A successful enqueue only acknowledges delivery to the queue. Check task status for completion.

On startup, a single process using the in-memory queue and a configured model can recover interrupted single-pass reviews even when the engine marker is absent. Recovery needs the saved diff and evidence of queue delivery, such as the stored queue target, a resume ID or an execution claim. It reuses the same review round and completed checkpoints without consuming another daily review slot. Unfinished work may run again and incur model usage.

Inspect records with missing or mismatched input, an unknown engine or unclear delivery history manually. Startup skips those single-pass reviews and shadow copies. Redis deployments use the stream and recorded delivery intents described above. They do not scan old reviews for replay.

In the single-pass engine, all initial assignments and requested revisions must succeed before publication. A failed revision leaves the original findings in the checkpoint. Retries reuse completed work and only a successful revision can replace the original result. If retries run out, the task fails without publishing a report or posting a comment.

Resuming an interrupted review discards any draft based on failed work. If an older version already overwrote a finding with a failed revision, the affected assignment runs again before revision. Previously successful tasks keep their reports.

For single-pass reviews, `EVOAGENT_AGENT_TOKEN_BUDGET` (default 8,000) is a soft limit per role invocation. Input and output tokens reported by the provider count across steps and retries, including unusable responses. Once the limit is reached, that invocation cannot request another completion or run another tool. A valid final answer is retained even if the last call crosses the limit. The execution trace records `token_budget_exceeded` with the limit, tokens used and overage.

Each new invocation gets its own allowance, including parallel assignments for the same role. The review ledger keeps prior usage across resumes. Calls without reported usage can leave the total below actual provider usage, so this limit cannot guarantee a maximum bill. Batched reviews have a separate metered task budget.

In single-pass reviews, `EVOAGENT_AGENT_TIME_BUDGET_SECONDS` (default 60) starts when a role is invoked. Each new invocation gets a fresh timer, including a later Lead phase or work restarted after a resume. Context preparation, requests, retry delays and tools share the same timer within one invocation.

At the deadline, the role stops starting model requests and tools. It skips a retry if the required delay would reach the deadline. Work already in flight can finish. A valid late answer is retained, and the trace records `time_budget_exceeded` with the configured seconds, elapsed milliseconds and overage in milliseconds. Reported usage still counts. This setting does not bound the total review duration or interrupt an active network call.

Each accepted resume consumes one daily review slot, in addition to the original review. Both the in-memory queue and Redis Streams reserve that slot in the same database transaction as the new round and any budget increase. When two requests target the same paused round, only the winner consumes a slot. A quota denial leaves the task and budget unchanged.

The slot counts once the transaction commits, even if queue submission later fails. Automatic retries of that round do not consume another slot. A later explicit resume of a failed, cancelled or newly paused task starts a new round.

Each explicit resume uses a new delivery ID and keeps the original task and completed batches. New batched reviews pin the Agent Skill catalog on first execution. A later activation does not change a paused review. Keep the original on-disk packages available until the review finishes. Older checkpoints without a catalog still use the active skills.

### Data Retention

Set `EVOAGENT_TASK_DATA_RETENTION_DAYS` to a positive number to periodically remove raw diffs, checkpoints and collaboration messages. The window starts when the latest review round succeeds, fails or is cancelled. Cleanup runs only after the full window has elapsed. A review created 60 days ago that fails today keeps its input for another 30 days under a 30-day policy.

Resuming a review protects its data while it runs. When that round ends, a new window starts. Later metadata edits do not extend it. Cleanup skips active and budget-paused tasks and records without a matching final trace event. Task rows, final reports and traces remain for audit.

If cleanup removes the diff before a resume takes effect, the resume is rejected without charging a review slot or sending a queue message.

Three independent opt-in windows cover the remaining metadata:

- `EVOAGENT_FAILURE_CASE_RETENTION_DAYS` removes resolved failure cases only; unresolved feedback is kept.
- `EVOAGENT_AUDIT_RETENTION_DAYS` removes audit rows older than the window.
- `EVOAGENT_ALERT_RETENTION_DAYS` removes resolved alerts only; open alerts are kept.

All four settings default to `0`, which disables that cleanup. Because audit rows are append-only by design, enable audit retention only when your compliance policy requires bounded storage.

### Tenant Lifecycle

Platform scope is separate from a tenant administrator's `manage` permission. Set `EVOAGENT_BOOTSTRAP_ADMIN_PLATFORM_ADMIN=true` for the initial operator, create tenants through `POST /v1/tenants`, and create an account in another tenant with `POST /v1/users` plus `tenant_id`. Platform scope can be granted or revoked through `/v1/platform/users/{username}/platform-admin`.

Usernames are global. `POST /v1/users` rejects a username that already exists instead of attaching a new membership to that account, so a tenant administrator cannot adopt an account from another tenant and reset its global password. Because the password, the active flag and platform scope live on the global user row, a tenant manager may only reset or disable an account that belongs to its own tenant and no other. Accounts shared across tenants and platform administrators need platform scope, and only platform administrators may issue a token for another user.

### Tenant Quotas

Daily review, token and cost limits default to `0` (unlimited) and can be overridden per tenant through `GET/POST /v1/tenant-quota`. Review creation returns HTTP `429` when a limit is exhausted; actual token and cost usage is recorded after each completed review.

### Repository Grants

Grants are optional for reviews. While a tenant has **no** grant rows, the original single-tenant behaviour is preserved for reviews. As soon as one grant exists, only listed repositories are accepted. Automatic repair is stricter: it pushes branches and draft PRs with the server's GitHub credentials, so `POST /v1/tasks/{id}/fix` always requires an explicit grant with `auto_fix=true`, even when the tenant has no other grants. Set `EVOAGENT_REQUIRE_AUTO_FIX_GRANT=false` to restore the legacy open behaviour, or `EVOAGENT_REQUIRE_REPOSITORY_GRANTS=true` to deny every repository until grants are added. Managers can use the API (all calls are tenant-scoped and audited):

```bash
curl -X POST http://127.0.0.1:8080/v1/repository-grants \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"repository":"org/repo","auto_fix":true}'
curl http://127.0.0.1:8080/v1/repository-grants -H "Authorization: Bearer $TOKEN"
curl -X DELETE "http://127.0.0.1:8080/v1/repository-grants?repository=org/repo" \
  -H "Authorization: Bearer $TOKEN"
```

### GitHub App Setup

`EVOAGENT_GITHUB_SETUP_STATE` is a high-entropy server secret that enables App setup; setup is disabled when it is blank. `/github/install` requires a `manage` Bearer token: it mints a one-time, tenant-bound setup state (10-minute TTL) and redirects to GitHub (`Accept: application/json` returns `{"url": ...}` instead). `/github/setup` accepts either that state or an authenticated `manage` token, and consumes the state on first use, so a leaked URL cannot be replayed. Installations that have not completed setup are rejected by the webhook handler unless `EVOAGENT_ALLOW_UNBOUND_INSTALLATIONS=true`; `EVOAGENT_PUBLIC_BASE_URL` is used for the post-setup redirect.

For repository tools, configure `EVOAGENT_REPOSITORY_ROOTS_JSON` on the server, for example `{"default":{"org/repo":"D:/checkouts/repo"}}`. Requests cannot select another server directory; an omitted `repository_root` uses the configured checkout. Without a mapping, review uses only the supplied diff. Paths resolving outside the checkout are rejected, and secret files (`.env` variants other than templates, `.ssh/`, private keys, and credential files) are never exposed to review tools.

Tasks pin their actual prompt version at creation. Canary tasks execute the candidate; shadow tasks execute a separate candidate task with independent checkpoints and no memory writes or GitHub publication. A task cannot change versions midway through a retry. Cancelled and failed tasks can resume; running tasks cannot. Failed webhook submissions keep a recoverable claim and reuse the same task on redelivery.

Redis delivery renews ownership, backs off before requeueing a failed task, and deduplicates successful logical deliveries for 24 hours. The stream and dead-letter stream are trimmed to `EVOAGENT_QUEUE_STREAM_MAXLEN` and `EVOAGENT_QUEUE_DLQ_MAXLEN`. Delivery remains at least once after outages or expiration of that window; external side effects should retain their own idempotency keys. Cancelling a task ends its delivery without retries, dead letters, or alerts.

If enqueue or resume times out, the queue may already have received the message. Check the task before submitting again. A producer can mark only its own pending, unclaimed round as failed. If cancellation was already requested, that round ends as cancelled instead. A later successful delivery clears the current error and preserves earlier events. Submitting a new review creates a separate task. A process exit before the first Redis write can still leave a pending task without a message.

### Redis delivery recovery

Messages rejected before a database claim, including repository mismatches, can enter the dead-letter stream without failing the referenced task. A valid delivery that exhausts its claim attempts can still fail an unowned task in the same round and epoch.

If a Redis worker loses its lease after saving a successful review, a redelivery can publish the pending summary from the stored report when automatic comments are enabled. Only the current round is eligible. Old reports without a pending marker are left alone. If GitHub accepts a comment before the marker is cleared, a retry uses the same PR marker to update the summary. GitHub and the database do not commit atomically. After comment retries are exhausted, use manual redelivery.

Use one database per queue. Stop producers and **all** workers, including embedded API workers, before upgrading, recovering or rolling back. Never mix worker versions. Back up both stores and verify the stream, consumer group, pending IDs and completion markers. Restore missing stream data from backup first. An epoch change only repairs coordination metadata.

Use the configured Store and Redis client from an offline maintenance session. Check that both point to the same deployment. Read `n = store.queue_delivery_epoch()` and verify the stored value against the incident record. For the default queue, import `TaskQueue` from `evoagent.adapters.task_queue`. For a custom stream, use its queue subclass.

- If the Redis epoch marker matches `n` but the counter is missing or invalid, reserve a new epoch with `store.advance_queue_delivery_epoch(expected_epoch=n)`. The next startup initializes the new counter.
- If the marker itself is missing, call `TaskQueue.recover_missing_epoch(store, client, expected_epoch=n)` with a Redis client configured with `decode_responses=True`. This reserves a fresh database epoch and creates both Redis keys only if both are absent.
- If interrupted, keep workers stopped and recheck both stores. After a database-only commit with the marker still missing, repeat recovery using the newly verified epoch. Never reset an existing counter. If the marker is behind, inspect the reserved epoch and its counter before restarting. Investigate conflicting or malformed metadata offline.

Restart one worker first. Verify queue readiness, pending delivery recovery and the absence of duplicate side effects before resuming traffic. Known lease loss stops subsequent guarded writes. Already-started external calls can still finish. Before rollback to a version without epochs, drain outstanding work and verify its counter can safely resume. Keep workers stopped if this cannot be established.

## Architecture

```text
HTTP / GitHub Webhook
        │
        ▼
 ReviewService ── TaskStore (SQLite / PostgreSQL)
        │
        ▼
        ReviewHarness (EvoReview Runtime / checkpoint / resume / budget / trace)
        │
        ├── DiffParser
        ├── Redis Streams / ACK / lease / retry / DLQ
        └── Agentic Lead/Workers
              ├── Lead: assigns the task once and judges risk; requests at most one rework round for high-risk tasks; final synthesis
              ├── Security Worker: inputs / permissions / sensitive data / dangerous call chains
              ├── Correctness/Reliability Worker: state / exceptions / concurrency / resources / compatibility
              ├── Critic Worker: one-shot blind review, counterexamples, and evidence challenges
              └── Gates: format, evidence, confidence, and finding gates
```

## Skills: Purpose and Authoring

The directories under `evoagent/skill_assets/` are agent Skill packages, not tool-connector directories. They are currently centered on the review domain because the product goal of this project is code review. A Skill's job is to inject a domain's judgment criteria, investigation steps, and output constraints into the model — not to execute SQL, call GitHub, or open network connections itself.

A Skill package contains at least one `SKILL.md`:

```text
evoagent/skill_assets/<skill-name>/
└── SKILL.md                 # YAML metadata + full operating instructions
```

The runtime reads the `SKILL.md` frontmatter:

- `name`: must match the directory name and use only lowercase letters, digits, and hyphens;
- `description`: used only for directory discovery and routing; it should state concisely when to enable the Skill;
- `allowed-tools`: the set of tool names the Skill permits a worker to use. It is a permission declaration and does not install or connect any tool; the effective permission is also intersected with the role's permissions.

The Markdown body after the frontmatter is the core of the Skill. It is injected into the relevant worker's context after the Lead selects the Skill, so it should be written as an executable review protocol rather than a few tag-style prompts. It is recommended to include at least: task boundaries, in/out-of-scope conditions, a step-by-step investigation flow, an edge-case checklist, evidence and severity criteria, false-positive exclusion rules, remediation and verification requirements, and stable output fields.

A Skill may attach text resources (such as spec excerpts, query templates, or checklists). The runtime includes resources in the Skill package and registers `read_skill_resource` only for selected Skills; resources cannot escape the package directory via path traversal or symlinks. Real tool connections are provided by the runtime's `RepositoryToolSuite`, external integrations, or plugins — a Skill only declares "which already-existing tools may be used".

The runtime flow is:

```text
Scan SKILL.md files on disk
        ↓ expose only name/description to the Lead
Lead selects the relevant Skill
        ↓ inject instructions and narrow allowed-tools
Worker gathers evidence with repository tools
        ↓
Finding gate validates format, evidence, confidence, and release conditions
```

Hardcoding Skill content into the global context is therefore not equivalent: doing so would make every task carry the full set of domain rules, increasing context length and cross-rule interference. The Skill mechanism enables per-task selection, tool-permission narrowing, hot-reloadable versions, and candidate evaluation/gating/rollback via `/v1/skill-evolution/*`. Rules that are only a sentence or two and have no independent selection value are better placed in the global prompt; only a group of rules with a clear boundary, scenario-based activation, or a need to evolve independently should become a Skill.

The built-in Skills in this repository already follow this structure with complete Mission, Review procedure, Checklist, Evidence/severity, Remediation/verification, and Output contract sections. To add a new Skill, copy one of the existing directories, replace those sections for the new domain, and call `POST /v1/skills/reload` so new tasks load the latest version.
