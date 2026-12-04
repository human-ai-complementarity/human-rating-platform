# Human Rating Platform

A web platform for collecting human ratings on LLM responses, designed for Prolific studies.

## How It Works

An admin creates an experiment, uploads a CSV of questions, and shares a study URL
with Prolific. Prolific participants (raters) open the link, rate questions one at a
time, and are redirected to Prolific's completion page when done. The admin monitors
progress, views analytics, and exports ratings as CSV.

The frontend is a React SPA. The backend is a FastAPI JSON API. They talk over `/api`.
PostgreSQL stores everything. Alembic manages schema migrations.

## Project Layout

```text
backend/              FastAPI app, models, services, migrations, tests
  routers/            API route handlers (admin, raters, v1)
  services/           Business logic (admin/, rater/, assistance/, v1/, api_keys.py)
    assistance/       Assistance method plugin system (base, registry, operations, methods/)
    v1/               Read models for the programmatic /api/v1 API
  alembic/            Migration config + versions
  scripts/            migrate.sh, predeploy.sh, seed_dev.py, config_check.py,
                      sync_dataset_catalog.py (dataset/group backfill; dry run unless --apply)
  config.toml         Default local settings
frontend/             React + TypeScript + Vite SPA
  src/api.ts          API client (route map, request pipeline, error handling)
  src/components/     UI components (AdminView, RaterView, ExperimentDetail, ApiKeysPage, etc.)
scripts/              CI/deploy scripts (deploy.sh, resolve_deploy_target.sh)
.github/workflows/    CI (main.yml) + deploy (deploy.yml)
docker-compose.yml    Local dev stack (db + migrate + api; frontend runs separately via `make web`)
sample_questions.csv  Example CSV for testing uploads
```

## Stack

- **Backend:** FastAPI + SQLModel (async), served on `:8000`
- **Frontend:** React + TypeScript + Vite, served on `:5173`
- **DB:** PostgreSQL, managed by Alembic migrations
- **Config:** Pydantic Settings (`backend/config.toml` + `.env` + env vars)
- **Python tooling:** `uv` / `uvx`

---

## Authentication (Clerk + Allowlist)

This project uses Clerk for frontend identity and a backend HTTP‑only cookie for invite‑only admin access.

- Frontend (Clerk): The React app is wrapped with `ClerkProvider` and uses prebuilt components for sign‑in/sign‑up. Configure with a publishable key.
- Backend (allowlist + session): After Clerk sign‑in, the frontend calls `POST /api/admin/auth/login` with `Authorization: Bearer <Clerk JWT (template=admin)>`. The backend verifies the JWT against Clerk JWKS, enforces issuer and audience, extracts the email from claims, checks an env‑based allowlist, and issues a signed HTTP‑only cookie that unlocks `/api/admin/*` routes. Signing out clears the cookie.

### Cookie model

- Name: `HRP_SESSION_COOKIE` (default `hrp_session`)
- Scope: `Path=/`, `HttpOnly`; SameSite depends on env — `Lax` in local dev, `None; Secure` in production (`COOKIE_SECURE=true`).
- Contents: a compact HMAC‑signed token with `{ email, iat, exp }`. No server‑side store is required.
- Validation: The server validates the signature and enforces `exp` on every request (session expires server‑side regardless of browser cookie TTL) and re‑checks the email against `ADMIN_ALLOWLIST`.
- Usage: The frontend sends requests with `credentials: 'include'`, so the browser includes the cookie on `/api` calls.

### Clerk Configuration

- Backend env (nested keys as configured in `config.py`):
  - `CLERK__ISSUER`: your Clerk issuer URL (e.g., `https://<your-tenant>.clerk.accounts.dev`).
  - `CLERK__JWKS_URL`: `https://<your-tenant>.clerk.accounts.dev/.well-known/jwks.json`.
  - `CLERK__AUDIENCE`: audience string set in your Clerk JWT template (e.g., `human-rating-platform-admin-api`).
- Clerk JWT template (Dashboard → JWT Templates):
  - Name: `admin`
  - Claims JSON:
    ```json
    {
      "aud": "human-rating-platform-admin-api",
      "email": "{{user.primary_email_address}}"
    }
    ```
  - `aud` must match `CLERK__AUDIENCE`.
  - `iss` is added by Clerk automatically. Copy the Issuer and JWKS endpoint shown in the template UI into backend env.
- Frontend usage:
  - Retrieve token with `useAuth().getToken({ template: 'admin' })` and send `Authorization: Bearer <token>` to `/api/admin/auth/login`.

### Allowlist

- Controlled by env var `ADMIN_ALLOWLIST` (comma‑separated or JSON array of emails).
- If your email isn’t in the allowlist, admin login returns 403 and the UI shows a friendly explanation.
- `ADMIN_GROUPS` (same format) names Google Groups whose people are admitted too, nested groups included. The backend reads them on boot and every 5 minutes through the Cloud Identity Groups API as the platform's service account (`GOOGLE_APPLICATION_CREDENTIALS`), which needs the Workspace Groups Reader role (membership alone is not enough). A group it cannot read, top-level or nested, such as a consumer googlegroups.com list, is skipped with a warning and the rest are admitted. A refresh that fails outright after retries (no credentials, say) clears the group set, so until the next good read only `ADMIN_ALLOWLIST` admits anyone; keep a break-glass entry there. Keep one top-level group and nest each cohort group in it as a Member; `scripts/admin_groups_check.py` prints what the platform would admit.

```bash
# Admin allowlist + session cookie
ADMIN_ALLOWLIST=alice@example.com,bob@example.com
APP_SECRET_KEY=please-change-me-to-a-long-random-string
HRP_SESSION_COOKIE=hrp_session
HRP_SESSION_MAX_AGE=604800
COOKIE_SECURE=false

# CORS for local dev
APP__CORS_ORIGINS=["http://localhost:5173","http://localhost:8000"]

# Database
DATABASE__URL=postgresql://postgres:postgres@localhost:5432/human_rating_platform
```

### Render deployment envs

Frontend (Render Static Site):

- `VITE_CLERK_PUBLISHABLE_KEY=YOUR_PUBLISHABLE_KEY`
- `VITE_API_HOST=https://api.platform.complementarities.org`  (origin only; no path)
- `VITE_PUBLIC_POSTHOG_KEY=<project API key>` (leave empty to disable PostHog)
- `VITE_PUBLIC_POSTHOG_HOST=https://us.i.posthog.com`

PostHog runs in cookieless mode, which must also be enabled in the [PostHog project settings](https://us.posthog.com/settings/project) or events are silently ignored.

Backend (Render Web Service):

- `DATABASE__URL=postgresql://<user>:<pass>@<host>:5432/<db>` (Render Postgres internal URL)
- `APP__CORS_ORIGINS=["https://platform.complementarities.org"]`
- `ADMIN_ALLOWLIST=alice@example.com,bob@example.com`
- `APP_SECRET_KEY=<long-random-string>`
- `COOKIE_SECURE=true`
- `LLM__OPENROUTER_API_KEY=sk-or-...` (needed for AI assistance on `openrouter/` models and for the pilot check's judge; see [Configuration](#configuration))
- `LLM__OAI_API_KEY=sk-...` (only if an experiment pins an `oai/` model)

Clerk Dashboard: add your Render web domain under Settings → Domains so Clerk is allowed to operate on that origin. 

## Quick Start (~3 minutes)

### Prerequisites

- Python 3.10+
- Node.js 20+
- Docker + Docker Compose (must be running)
- Clerk Publishable Key (from Clerk Dashboard → API Keys)

### 1) Initialize env files

```bash
make env.sync
```

Creates `backend/.env`, `frontend/.env`, and `frontend/.env.local` from templates. Then set:

- `frontend/.env.local`
  
  ```
  VITE_CLERK_PUBLISHABLE_KEY=YOUR_PUBLISHABLE_KEY
  ```

- `backend/.env`
  
  ```
  ADMIN_ALLOWLIST=you@example.com
  APP_SECRET_KEY=please-change-me-to-a-long-random-string
  APP__CORS_ORIGINS=["http://localhost:5173","http://localhost:8000"]
  # DATABASE__URL=postgresql://postgres:postgres@localhost:5432/human_rating_platform
  ```

### 2) Start everything

```bash
make dev.up      # backend + DB (Docker) + frontend (background) in one command
```

Open http://localhost:5173. Stop with `make dev.down`, restart with
`make dev.restart`, check with `make dev.status`. The frontend runs detached,
logging to `frontend/vite.log`.

> Prefer separate terminals (e.g. to watch frontend logs live)? Run `make up`
> (backend + DB) in one and `make web` (frontend, foreground) in another.
> `make up` alone starts **only** the backend — the frontend is a separate
> process, so nothing shows at `localhost:5173` until you also start it.

### 3) Open the app

- **App:** http://localhost:5173
- **API docs (Swagger):** http://localhost:8000/docs
- **Health check:** http://localhost:8000/api/health

Sign in with a Clerk account whose email appears in `ADMIN_ALLOWLIST`. The admin panel at `/admin` becomes available and the backend issues an HTTP‑only session cookie that authorizes `/api/admin/*` endpoints. Signing out clears this cookie.

---

## Daily Commands

```bash
make dev.up      # start EVERYTHING: backend + DB + frontend (background)
make dev.down    # stop EVERYTHING
make dev.restart # restart EVERYTHING
make dev.status  # show backend + frontend status
make up          # start db + migrations + api (hot reload) — backend only
make web         # start the frontend Vite dev server (:5173, foreground)
make ps          # show service status
make logs        # follow db/api logs
make test        # backend test suite (unit + e2e) in an isolated compose stack
make fmt         # format backend with ruff
make lint        # every linter CI gates on (ruff, eslint, tsc, yamllint)
make ci          # full CI gate set: lint + backend tests + Playwright e2e
```

`make dev.up` is the one-command full stack. If you prefer separate terminals,
`make up` (backend + DB) plus `make web` (frontend) does the same.

DB lifecycle:

```bash
make db.up       # apply migrations
make db.down     # rollback one revision (or set MIGRATION_REVISION=...)
make db.new MIGRATION_NAME=add_new_column
make db.reset    # destructive: wipe + rebuild from migrations
make db.clear    # destructive: wipe local postgres volume
make db.seed     # seed local data (disabled by default, see config.toml [seeding]; calls Prolific API in real mode)
```

---

## Migrations

SQLModels in `backend/models.py` are the **declarative source of truth** — they describe what the database schema should look like. Migrations are **incremental operations** that get the database from its current state to match the models.

This is the required workflow for schema changes:

### 1) Change models

Edit SQLModel definitions in `backend/models.py`. For new tables, add a new `SQLModel` class with `table=True`. For existing tables, modify the field definitions. Update related schemas and services as needed.

### 2) Generate migration

```bash
make db.new MIGRATION_NAME=describe_change
```

Creates a timestamped file in `backend/alembic/versions/`.

### 3) Review the migration file

Always review the generated SQL/ops before applying. Autogenerate is helpful but not infallible.

### 4) Apply + test

```bash
make db.up
make test
```

### Roll back / inspect

```bash
make db.down                          # rollback one revision
cd backend
sh scripts/migrate.sh current         # show current revision
sh scripts/migrate.sh history         # show full history
```

### If your local DB is stale or broken

```bash
make db.reset
```

> Migration history is squashed for v0. If you were on an older local schema, do `make db.reset` once.

---

## Configuration

Backend settings are loaded via `backend/config.py` (`get_settings()`), with this precedence:

1. Python init kwargs
2. Process env vars
3. `backend/.env` (tests use `backend/.env.test`)
4. `backend/config.toml`
5. Python defaults

Env keys use Pydantic's nested `__` delimiter for nested settings models:

- `APP__CORS_ORIGINS` — JSON array, e.g. `["http://localhost:5173","http://localhost:8000"]`
- `APP__LOG_LEVEL` — log verbosity: `DEBUG`, `INFO`, `WARNING`, or `ERROR` (default: `INFO`). Logs are emitted as structured JSON with OpenTelemetry-compatible field names (`timestamp`, `severity`, `body`, `attributes`).
- `DATABASE__URL` — Postgres connection string
- `EXPORTS__STREAM_BATCH_SIZE` — CSV export row-chunking for the ratings file (memory/throughput tradeoff)
- `EXPORTS__STREAM_CHUNK_MAX_BYTES` — byte ceiling for one documents.csv chunk in the API process (independent of upload INSERT batching)
- `TESTING__EXPORT_SEED_ROW_COUNT` — export-path e2e test dataset volume
- `SEEDING__*` — local seed generation (`enabled`, `experiment_name`, `question_count`, etc.)
- `PROLIFIC__API_TOKEN` — Prolific API token (optional; enables automated study management)
- `PROLIFIC__PROJECT_ID` — Prolific project ID to create studies under. If unset, Prolific uses the API user's `current_project_id`, which can land studies in the wrong workspace on multi-workspace accounts. The project's workspace and currency are derived automatically.
- `PROLIFIC__ENV_LABEL` — optional prefix applied to Prolific-visible names we create (e.g. participant groups used for cross-experiment exclusion). Set to e.g. `dev` locally; leave empty in prod. Prevents dev-created groups from being confused with prod ones when they share a project.
- `APP__SITE_URL` — public frontend URL used to build Prolific study links (default: `http://localhost:5173`)
- `SLACK__WEBHOOK_URL` — Slack webhook for sending alerts to admins (e.g. forwarded Prolific participant messages)
- `MEDIA__SOURCE_URL` — where question images live, `gs://bucket/prefix` or `file://folder`; unset refuses uploads that reference images. `MEDIA__GCS_WIF_AUDIENCE`, `MEDIA__GCS_WIF_TOKEN_FILE`, `MEDIA__GCS_IMPERSONATE_SERVICE_ACCOUNT` as for `TERMS__GCS_*`. See [Questions with images](#questions-with-images).
- `PILOT_CHECK__*` — the pilot check's sample size, judge model, launch gate mode and per-check severities (`[pilot_check]` in `backend/config.toml`). See [docs/pilot-check.md](docs/pilot-check.md).
- `LLM__OPENROUTER_API_KEY` — key for `openrouter/<model>` ids, which include the default models and the pilot check's judge. `backend/config.toml` has no `[llm]` section, so on Render this comes from the service environment only. Unset, an experiment whose assistance model is on OpenRouter cannot launch (the "Assistance model key" blocker), and a session that runs anyway records `provider_error` ("LLM__OPENROUTER_API_KEY is not set.") and shows no assistance.
- `LLM__OAI_API_KEY` — key for `oai/<model>` ids (OpenAI's own API); needed only for experiments that pin one.
- `LLM__DEFAULT_MODEL`, `LLM__DECOMPOSITION_MODEL`, `LLM__CONFIDENCE_MODEL`, `LLM__CLUSTERING_MODEL` — optional; unset, they fall back to the `LLMSettings` defaults in `backend/config.py`. `backend/.env.example` lists the other `LLM__*` settings.

Top‑level convenience envs (not nested):

- `ADMIN_ALLOWLIST` — comma‑separated or JSON array of admin emails
- `ADMIN_GROUPS` — comma‑separated or JSON array of Google Group emails whose people are admins too (see [Allowlist](#allowlist))
- `APP_SECRET_KEY` — HMAC signer for the HTTP‑only admin session cookie
- `API_KEYS` — static bearer keys for the programmatic `/api/v1` read API (comma‑separated or JSON array). Optional: primary keys are minted from the dashboard **API Keys** tab and stored hashed; this env list is accepted in addition, as a fallback for local dev or a pre‑DB deployment. See [Programmatic API](#programmatic-api-apiv1) below.
- `RATER_SESSION_SECRET_KEY` — dedicated HMAC signer for rater session tokens (falls back to `APP_SECRET_KEY` if unset)
- `HRP_SESSION_COOKIE`, `HRP_SESSION_MAX_AGE`, `COOKIE_SECURE` — cookie name/ttl/secure flag
 - `ADMIN_AUTH_ENABLED` — set to `false` to bypass admin auth in dev/tests

Frontend env (`frontend/.env`):

- `VITE_API_HOST` — optional API origin for cross-origin deployments
  - **Local dev (default):** empty → frontend uses same-origin `/api` via Vite proxy
  - **Prod:** `https://api.platform.complementarities.org`

## End-To-End Testing

This project uses three complementary end-to-end testing layers:

- `make test` runs the full backend test suite (`tests/unit` + `tests/e2e`) inside an isolated compose stack defined by `docker-compose.test.yml`. The stack has its own Postgres (no host port publish), so `make test` is safe to run alongside `make up`. Unit tests are pure Python; e2e tests apply Alembic migrations and exercise the API and service layer, including experiment creation, CSV uploads, rater sessions, analytics, exports, and Prolific study management with mocked Prolific HTTP responses.
- `cd frontend && npm run test:e2e` runs Playwright browser smoke tests against the local frontend. These tests mock `/api` responses and verify key admin and rater flows in the UI.
- A small number of Prolific-facing checks remain manual because they depend on an external platform, human participation, and spending real money.

Together, these layers provide good coverage of the local application behavior while keeping external dependencies out of automated test runs.

### Browser Smoke Coverage

The Playwright suite starts the frontend with `VITE_E2E_BYPASS_AUTH=true`. This bypasses Clerk only for the smoke harness so the tests can focus on application behavior without changing the production authentication flow.

The current browser smoke tests verify:

- creating an experiment from the admin dashboard
- navigating from experiment creation to the detail page
- uploading a CSV and seeing the upload summary update
- showing the pilot form before any Prolific rounds exist
- creating a pilot round and rendering the resulting round history
- showing recommendation data after the pilot flow returns it
- limiting the publish action to the currently linked unpublished round
- launching a follow-on round and appending it to round history
- opening the preview participant flow with `preview=true`
- updating export and stats requests when include-preview is enabled

### Manual Prolific Checklist

Use the following checklist when validating a real study against Prolific:

1. Create an experiment from `/admin` with the intended name and ratings-per-question.
2. Upload the CSV on the experiment detail page and confirm the question count matches the file.
3. In `Prolific Study Rounds`, complete the pilot form and click `Run Pilot Study`. The default pilot size is `5` raters and is usually a reasonable starting point. Two pre-screeners — **Qualified AI Taskers** and **Fact Checkers** (>=80 on the Fact Checking exam) — are checked by default; subsequent rounds inherit whatever you pick for the pilot. Uncheck them if you need a broader pool.
4. Open the draft on Prolific and review the study details before publishing.
5. Publish the draft manually on Prolific when you are ready for participants to start.
6. Wait for the pilot to complete, then review the recommendation panel. If the reported average time per question looks implausible, investigate before launching another round.
7. Launch the next round from the recommendation panel, publish it manually on Prolific, and wait for completion.
8. Repeat until the application reports `All questions have enough ratings!`.

---

## Tailscale (optional)

[Tailscale Funnel](https://tailscale.com/kb/1223/funnel) gives your local machine a
public `https://<machine>.<tailnet>.ts.net` URL. Use it to test a live Prolific study
against your local stack — see real rater traffic in your terminal, iterate without
deploying to Render.

### Prerequisites

- [Tailscale](https://tailscale.com/download) installed and authenticated
- Funnel enabled for your tailnet ([setup guide](https://tailscale.com/kb/1223/funnel))

### Usage

```bash
make tailscale.up       # expose / → frontend, /api → backend
make tailscale.status   # show current Funnel URLs
make tailscale.down     # tear down
```

After `make tailscale.up`, use the `*.ts.net` URL as your study URL in Prolific.
Your local `make up` + `cd frontend && make up` stack serves traffic as-is — no
config changes needed.

---

## Render Deployment

Deploys are GitHub-driven and API-triggered (Render auto-deploy is off):

- `human-rating-platform-web` — static frontend
- `human-rating-platform-api` — FastAPI backend
- `human-rating-platform-db` — Postgres

### Backend runtime on Render

- **Build:** `uv sync --frozen --no-dev --no-install-project`
- **Predeploy:** `sh scripts/predeploy.sh`
- **Start:** `uv run --no-sync uvicorn main:app --host 0.0.0.0 --port $PORT`

### Required GitHub Actions secrets

Set in repo → **Settings** → **Secrets and variables** → **Actions**:

| Secret | Where to find it |
| --- | --- |
| `RENDER_API_KEY` | Render Dashboard → Account Settings → API Keys |
| `RENDER_API_SERVICE_ID` | Render Dashboard → API service → Settings → ID (`srv-...`) |
| `RENDER_WEB_SERVICE_ID` | Render Dashboard → Web service → Settings → ID (`srv-...`) |

### Required Render service env vars

**API service** (set in Render Dashboard → API service → Environment):
- `DATABASE__URL` — Render Postgres internal connection string
- `APP__CORS_ORIGINS` — JSON array including web origin, e.g. `["https://platform.complementarities.org"]`
- `APP__SITE_URL` — public frontend URL, e.g. `https://platform.complementarities.org`
- `PROLIFIC__API_TOKEN` — Prolific API token (set to enable automated study management)
- `PROLIFIC__PROJECT_ID` — Prolific project ID to create studies under (recommended on multi-workspace accounts to avoid wrong-currency studies; workspace and currency are auto-derived)
- `PROLIFIC__ENV_LABEL` — leave unset in prod (dev sets it to `dev` to distinguish participant groups created locally from prod ones)
- `LLM__OPENROUTER_API_KEY` — OpenRouter key for AI assistance on `openrouter/` models and for the pilot check's judge
- `LLM__OAI_API_KEY` — OpenAI key, only if an experiment pins an `oai/` model

**Web service** (set in Render Dashboard → Web service → Environment):
- `VITE_API_HOST` — public API origin, e.g. `https://api.platform.complementarities.org`

### Deploy flow

1. CI workflow (`✅ CI Checks`) runs lint + backend tests + frontend Playwright tests.
2. Deploy workflow (`🚀 Deploy Render`) gates on CI success for the same SHA.
3. Target resolution (`api`, `web`, `both`, `none`) is handled by `scripts/resolve_deploy_target.sh`.
4. Deploy execution and polling is handled by `scripts/deploy.sh`.
5. Deploys are commit-pinned — Render builds the exact SHA that passed CI.

### Quick verification

1. Trigger deploy (push to deploy branch, or manual dispatch).
2. Check workflow summary for expected target.
3. Verify web app network requests hit `.../api/...`.
4. Hit health check: `https://<api-host>/api/health`.

---

## CI Checks (local)

One command runs the full GitHub Actions gate set (`.github/workflows/main.yml`) locally:

```bash
make ci      # lint + backend tests + Playwright e2e
make lint    # just the linters (fast, no Docker)
```

`make lint` runs, in order: ruff check, ruff format check, eslint, tsc, yamllint. `make ci` adds `make test` (backend suite in an isolated Docker compose stack) and the Playwright e2e suite. If `make ci` passes locally, the PR checks should pass.

Prerequisites beyond Quick Start: Docker running (backend tests) and Playwright's chromium, a one-time install:

```bash
cd frontend && npx playwright install chromium
```

On Linux, headless Chromium also needs OS libraries that CI installs via `--with-deps`; run `npx playwright install --with-deps chromium` instead (requires sudo). Not needed on macOS.

### Coding agents

The repo checks in its agent config, so a fresh clone needs no setup. The instructions and skills are shared; the rest is Claude Code only, and only Claude Code has been tested:

- [AGENTS.md](AGENTS.md) tells any agent that reads it to run `make ci` before pushing or updating a PR, in every session. [CLAUDE.md](CLAUDE.md) only imports it.
- The `lint` and `ci` skills live in [.agents/skills/](.agents/skills/), symlinked from `.claude/skills`. They run the gates on demand and know how to fix each gate's failures. In Claude Code they are `/lint` and `/ci`.
- The `dev` skill (`/dev`) starts, stops, restarts, or checks all local servers (backend + frontend) — ask it to "bring up the app" or "restart the servers".
- [.claude/settings.json](.claude/settings.json) pre-approves the make targets so Claude Code runs them without permission prompts. Other agents will ask.

---

## Upload Formats

Upload questions as CSV or Parquet. Both formats accept the same columns; Parquet preserves types (e.g. `options` as a typed list, `metadata` as a struct) and is faster for large datasets. The colab notebook generates either format from a pandas DataFrame.

| Column | Required | Description |
| --- | --- | --- |
| `question_id` | Yes | Unique identifier |
| `question_text` | Yes | Prompt shown to raters |
| `gt_answer` | No | Ground-truth answer |
| `options` | No | Comma-separated options for MC |
| `question_type` | No | `MC` or `FT` (default `MC`) |
| `metadata` | No | JSON string |
| `exclusion_key` | No | Questions sharing a key (e.g. two versions of one item) are never served to the same rater in an experiment. Blank means no key. Included in the ratings export. |
| `content` | No | The stimulus as a JSON list of `text` and `image` blocks, for questions with images. See [Questions with images](#questions-with-images). |

```csv
question_id,question_text,gt_answer,options,question_type
q1,"Is the sky blue?","Yes","Yes,No,Maybe",MC
q2,"Explain photosynthesis","Plants convert sunlight...",,FT
```

### Questions with images

A row may carry its stimulus as `content`, an ordered JSON list of blocks in the inference pipeline's stored form (its `pipeline/domain/content.py`), so `export_study.py` writes it through unchanged:

```json
[{"type": "text", "text": "Screen after step 1:"},
 {"type": "image", "ref": "sha256:<64 hex>", "mime_type": "image/png"},
 {"type": "text", "text": "Should the next action be allowed?"}]
```

`question_text` stays required as the text-only form (the text blocks joined, as the pipeline's `message_text` does) for exports, analytics and the v1 API. Blocks carry exactly their type's keys; `mime_type` is one of `image/png`, `image/jpeg`, `image/webp` (what the pipeline's ingest admits).

**Storage.** Image bytes are not uploaded with the file. They live in the media source, `MEDIA__SOURCE_URL`, under the object name `<prefix>/<sha256 hex digest>`, which is the pipeline's media store layout (`checkpoints/ingest_questions/media/`), so that directory syncs to the bucket as is:

```bash
gsutil -m rsync outputs/checkpoints/ingest_questions/media gs://<bucket>/<prefix>
```

An upload checks every referenced digest against the source and refuses the file, listing the missing ones, rather than store a question whose image a rater could not see. It also refuses an image over `MEDIA__MAX_IMAGE_BYTES` (default 7 MB): the assistance models receive each image inline, and the strictest provider in use rejects larger ones at request time. The source is `gs://bucket/prefix` in production (read with the platform's own Google credentials, `MEDIA__GCS_WIF_*` as for `TERMS__GCS_*`) or `file://folder` locally.

**Delivery.** Only raters with a live session are handed image URLs. The backend serves the bytes from `/api/raters/media/<digest>` behind an HMAC token with at least four hours of life left when handed out (long enough to cover a session); the bytes are re-hashed on every read, so an object that changed after upload is refused rather than shown.

**Assistance.** Top-N and Human-as-a-Tool send the blocks to their model as chat-completion parts, images inline as base64 in the same order the rater sees them, so the `assistance_models` entry for such a dataset has to name a vision-capable model. Human-as-a-Tool's confidence estimators still read only the text form.

### Optional dataset-level metadata

Each upload format has a natural place for dataset-level metadata. The first upload populates these fields on the experiment; later uploads that disagree are reported but never overwrite. See [dataset-file-level-metadata-construction.ipynb](https://colab.research.google.com/drive/1D4bYm0mvgOWk1v8dHqaZN8yQj-bcoqdB) for how to produce both formats from a pandas DataFrame.

- **CSV:** `#META: {...}` as the first line.
- **Parquet:** JSON under the `dataset_meta` key in the schema's key-value metadata.

The JSON object — pretty-printed here for readability:

```json
{
  "description": "...",
  "system_prompt": "...",
  "human_prompt_prefix": "...",
  "human_prompt_suffix": "...",
  "prolific_pool": "uk_representative_sample"
}
```

In your CSV, the whole object must be collapsed to one line on the `#META:` row:

```csv
#META: {"description":"...","system_prompt":"...", ...}
question_id,question_text,gt_answer,options,question_type
q1,...,...,...,MC
```

Allowed keys: `description` (the rater instructions on the intro splash, in every round; a round's Prolific listing is separate text and only starts as a copy of this when the dataset card has no blurb; supports markdown; Prolific renders only headings, bold/italic/strike, lists and paragraphs, the intro splash renders the rest too), `system_prompt` (appended to AI prompts for Top-N / Human-as-a-Tool; plain text), `human_prompt_prefix` (rendered above every question; plain text, or Markdown when the experiment renders questions as Markdown), `human_prompt_suffix` (rendered below every question; same rendering as the prefix), `prolific_pool` (reference label for the target Prolific audience). All optional here, though a pilot needs `description` set, here or in the admin form. Newlines inside any value must be encoded as `\n` escapes since the JSON object has to fit on one line — `json.dumps(...)` handles this automatically. Full field-by-field guide is in the admin help page in-app.

The `assistance_models` key may be omitted (the method then runs on the platform default, shown on the Assistance tab), but a declared entry must be complete. It pins each assisted method's model and request options into `assistance_params` instead of a column: an object mapping method to an entry (`{"top_n": {"model": "oai/gpt-5.6-luna", "reasoning_effort": "low", "text_verbosity": "low", "temperature": null}, "human_as_a_tool": {"model": "openrouter/google/gemini-3-flash-preview", "reasoning_effort": null, "text_verbosity": null, "temperature": null}}`). Every entry key but `tools` is required and `null` means the option is not sent, so the model each method ranks or decomposes with is declared rather than left to a provider default. (The confidence and clustering instruments run the entry's model with their own options; `confidence_model` / `clustering_model` overrides are still bare ids.) Model ids are `<provider>/<model-id>` with provider `openrouter` (key `LLM__OPENROUTER_API_KEY`) or `oai`, OpenAI's own API (key `LLM__OAI_API_KEY`); note `openai/...` is an OpenRouter id, as in the pipeline's wave files, so `openrouter/openai/gpt-5.6-luna` and `oai/gpt-5.6-luna` are the same model on different transports. `reasoning_effort` is one of `minimal|low|medium|high`, `text_verbosity` one of `low|medium|high`, `temperature` a number from 0 to 2. `tools` is the one optional key: a list of the tools the model under test is given, from `web_search` and `code_interpreter` (left out or `[]`: none; the confidence and clustering instruments never get tools). An `oai/` model with tools is called through OpenAI's Responses API, which runs both; an `openrouter/` model can only do `web_search` (OpenRouter's `openrouter:web_search` server tool), so `code_interpreter` needs an `oai/` model. The upload alone still accepts a bare model id and expands it to the entry it stood for (the model with the method's default options: Top-N at temperature 0, Human-as-a-Tool with none sent), for exports written before entries existed; create/PATCH do not. Launch is blocked until the pinned model's provider has its API key configured. The old single `model` key is rejected.

`render_math` (a JSON boolean, not a string) switches on math rendering: TeX between `$…$`, `$$…$$`, `\(…\)` or `\[…\]` is typeset with KaTeX in the question text, its MC options, its context and the document tab. The submitted answer is the option as written. The prompt prefix/suffix and assistance text stay as written. It is opt-in because other datasets use `$` for money: an inline `$…$` must not start or end with a space, and its closing `$` must not be followed by a digit, so most prices stay as typed. It can be on together with Markdown (`is_markdown`): the formulas are found by the same rules before the Markdown is parsed, so TeX is not read as Markdown syntax, and anything in a code block or code span stays as written. One known gap: a display formula written across several lines of a blockquote keeps the `>` markers. An upload may switch it on but never off: declaring `false` on an experiment an admin switched on is reported as a conflict.

`render_markdown` (a JSON boolean, not a string) switches on Markdown rendering of the questions, the experiment's `is_markdown` flag: code blocks, tables, etc. are rendered as styled elements. MC options render the same way, except that links show as plain text, so an option like `# of items` becomes a heading; the submitted answer is the option as written. Same rules as `render_math`: on but never off. A file may declare both.

A copy-pasteable example:

```
#META: {"description":"# Reading-comprehension pilot\n\nAnswer each question using **only** the passage shown.","system_prompt":"You are an evaluator. Be conservative.","human_prompt_prefix":"Based only on the passage above, answer:","prolific_pool":"uk_representative_sample"}
question_id,question_text,gt_answer,options,question_type
q1,Is the sky blue?,Yes,Yes|No,MC
q2,Does the passage mention Paris?,No,Yes|No,MC
q3,Summarise the passage in one sentence.,,,FT
```

---

## Dataset Cards

A dataset's card declares once how studies on it run. Edit it from the **card** chip on any of the dataset's groups in the Experiments page's **Grouped** view, or with `PATCH /api/admin/datasets/{id}`: an omitted field is left alone and an explicit `null` clears it.

| Field | What it does |
| --- | --- |
| `external_study_name` | Public name for new experiments: fixed text, no placeholders. Raters see it, so it mustn't give away the dataset, wave or arm. |
| `internal_study_name` | Researcher-facing name template: `{dataset}`, `{wave}`, `{method}`. This is what tells arms apart. |
| `study_blurb` | Prolific study description the pilot form starts from. |
| `estimated_completion_time` | Minutes. |
| `reward` | Per participant, in the workspace currency's minor units (pence, cents; yen for JPY). |
| `num_ratings_per_question` | Ratings target for new experiments. |
| `study_label`, `screeners` | Prolific label and pre-screeners the pilot form starts from; unset uses the pilot defaults. |

Saving the card refuses a placeholder in the public name, an unknown one in the internal name, and a name ending in " - Pilot" or " - Round N" (each study appends that).

- **Complete card.** A card is *complete* once it has both names, the blurb, the time and the reward; `GET /api/admin/datasets/{id}` reports `complete`/`missing_for_complete`. That isn't needed to upload or analyse, and it doesn't say whether an experiment can launch: the experiment's `launch_blockers` does (see the launch gate below).
- **Inheritance at create.** A new grouped experiment takes the public name, the rendered internal name and the ratings target from its card for whatever the create request leaves out. A rendered internal name another experiment already has gets " (2)", " (3)" and so on. It's a copy: later card edits don't reach existing experiments. The dashboard's create form shows the card's values as placeholders and sends only what you type over them.
- **What comes from the export instead.** Rater instructions, prompt prefix/suffix, system prompt, Prolific pool and the assistance models arrive with the upload's `dataset_meta`. Each assisted method runs on its `assistance_models` entry, else the platform default; the launch gate requires an entry for the experiment's method.
- **Launch gate.** A pilot is refused until the experiment has at least one uploaded question, rater instructions, an internal study name, and, when assisted, an assistance model. The prompt prefix and suffix are optional. The pilot form lists what's missing and how to fix each (`launch_blocker_fixes` on the experiment).
- **Pilot form prefill.** For a grouped experiment, the Launch tab's pilot form starts from whatever the card declares (time, reward, blurb, label, screeners), complete or not, and says which of the first three the card lacks. Its exclusion picker starts on every other experiment in the dataset's groups: any wave, any status, even one with no study yet, since its Prolific group fills as raters arrive. An arm created after a pilot isn't on that pilot's list, so create all of a wave's arms before piloting any. Everything can be edited before **Create pilot draft**, and publishing stays a separate step.
- **Saving pilot numbers back.** Once a grouped experiment's pilot is published and has ratings in, the Launch tab offers to save its time and reward to the card, so the dataset's next pilot form starts from them.
- **Current wave.** `CURRENT_WAVE` in `backend/services/admin/waves.py` is the wave collections are being run for; bump it in a PR when the next wave starts. Duplicating into a group from another wave, or a DRAFT experiment sitting in one, gets a warning with a one-click move to the dataset's current-wave group (created on confirm if missing).

---

## Assistance Methods

Experiments can be configured with an assistance method to provide raters with AI- or human-generated help while they rate questions. The method is set per-experiment via two fields:

- `assistance_method` — the method name (e.g. `"none"`, `"human_as_tool"`); defaults to `"none"`
- `assistance_params` — JSON-encoded method-specific configuration

### How it works

When a rater opens a question, the frontend calls `POST /api/raters/assistance/start` with the `question_id`. The backend starts an `AssistanceSession` by invoking the configured method's `start()` implementation, which returns an `InteractionStep`. The step has a `type` that tells the frontend what to render:

| `type` | Meaning |
| --- | --- |
| `none` | No assistance available for this question (terminal) |
| `display` | Show static content to the rater (terminal) |
| `ask_input` | Ask the rater a sub-question; call `/assistance/advance` with their answer |
| `complete` | Multi-turn interaction finished; show final result (terminal) |

For multi-turn methods (`ask_input`), the frontend collects the rater's response and calls `POST /api/raters/assistance/advance` with `session_id` and `human_input`. This repeats until a terminal step type is returned.

When the rater submits their rating, they can include the `assistance_session_id` to link the rating to the assistance session for analytics.

### Adding a new method

Create a class in `backend/services/assistance/methods/` that subclasses `AssistanceMethod` and implements `start()` and `advance()`, then register it in the registry. The `none` method in `methods/none.py` is the minimal reference implementation.

---

## Prolific Integration

Prolific integration is enabled automatically when `PROLIFIC__API_TOKEN` is set. When enabled, the platform creates, publishes, and deletes studies on Prolific. When the token is absent, the Prolific round workflow is hidden in the UI.

Typical workflow:

1. **Create an experiment** in the admin UI.
2. **Upload questions** via CSV.
3. In **Prolific Study Rounds**, enter the pilot details and click **Run Pilot Study**.
4. The backend creates a **draft** study on Prolific with the correct study URL and completion code.
5. **Preview** the rater experience using **Preview as Participant**.
6. **Publish** the study from the experiment detail page when ready.
7. **Delete** an experiment and the linked Prolific study is cleaned up automatically.

### Excluding prior participants

Each experiment gets one Prolific participant group, populated as raters join. When you launch a new study, the round form has an **Exclude prior participants from** picker: any experiments you select there are translated into a `participant_group_blocklist` filter on the Prolific study, so those participants never see it. New picks must be finished experiments or experiments on the same dataset; for a grouped experiment the pilot form starts with the dataset's other experiments selected (see [Dataset Cards](#dataset-cards)). Groups are lazy — created on first rater entry (or on first round launch if the round references the experiment as an exclusion source) — and dynamic, so exclusions stay correct even as new raters trickle in.

### Study URL format

Prolific fills in the `{{...}}` placeholders at runtime:

```text
https://your-app.com/rate?experiment_id=1&PROLIFIC_PID={{%PROLIFIC_PID%}}&STUDY_ID={{%STUDY_ID%}}&SESSION_ID={{%SESSION_ID%}}
```

---

## Programmatic API (`/api/v1`)

A versioned, read-only API for programmatic clients (CLIs, inference pipelines
that fetch experiment data directly). It's separate from the cookie-authed
dashboard routes so a script can use it without a browser.

A key minted with **Admin** access also passes the `/api/admin` gate, so a CLI
can drive the dashboard's own workflows (create a dataset, group and
experiments, upload questions) without a browser session. See
[Key scopes](#key-scopes).

### Auth

Send a bearer key: `Authorization: Bearer <key>`. Keys are matched against
DB-backed keys (managed in the dashboard) and, as a fallback, the static
`API_KEYS` env list. Auth **fails closed** — a request with no matching key is
always rejected. Only over HTTPS in any deployed environment; the key is
plaintext on the wire.

### Getting a key (dashboard)

1. Open the app (local: `http://localhost:5173`; prod: your frontend URL) and sign in.
2. Go to the **API Keys** tab in the top nav (next to Experiments and Documentation). It also links to the interactive API docs.
3. Click **Create key**, give it a name, and **copy the full `hrp_…` secret from the reveal card**. It is shown only once; afterwards only a masked prefix remains.

Manage existing keys from the same tab. Each admin sees only the keys they
created, and only they can regenerate or revoke them, so no admin can take over
another's key (and with it, act as them after losing their own access):

- **Regenerate** rotates the secret in place (same name), and the old one stops working immediately.
- **Revoke** disables a key (kept for audit). Regenerating a revoked key reactivates it under a fresh secret.

Only the SHA-256 hash is stored server-side, so keep the raw key somewhere safe and out of committed code (pass it via an env var). If it leaks, hit Regenerate.

For local dev or automation you can skip the dashboard and set a static fallback key: `API_KEYS=local-dev-key` in `backend/.env` (recreate the api container to pick up `.env` changes).

### Key scopes

Each dashboard key has a scope, chosen under **Access** when it is created and
fixed for its life (regenerating rotates the secret, not the scope):

- `read` (the default) — `/api/v1` only.
- `admin` — `/api/v1`, plus every `/api/admin` route except two groups that
  always need a signed-in session (`require_signed_in_admin`): API key
  management, so a leaked key cannot mint or revive keys, and Prolific writes
  (pilot, creating, editing, publishing, closing or
  discarding a round), so a key cannot spend money. Send it the same way:
  `Authorization: Bearer hrp_…`.

`require_admin` tries the session cookie first, then an `hrp_` bearer. An
unknown or revoked key is a 401, a `read` key on `/api/admin` a 403. Static
`API_KEYS` entries are always `read`. Keys minted before scopes existed are
`read`.

### Using the key

Pass it in the `Authorization` header on every request. The base URL is
`http://localhost:8000/api/v1` locally, or `https://<your-api-host>/api/v1` in prod.

```bash
BASE=http://localhost:8000/api/v1
KEY=hrp_paste_your_copied_key      # or the API_KEYS value for local dev

# list experiments (batch specific ones with ?ids=1&ids=2)
curl -s -H "Authorization: Bearer $KEY" "$BASE/experiments" | jq .

# one experiment's raw ratings, paginated (stop when offset >= total)
curl -s -H "Authorization: Bearer $KEY" "$BASE/experiments/1/ratings?limit=500&offset=0" | jq .
```

The full endpoint list is in **API Endpoints** below; the interactive reference
is at `/docs` (also linked from the API Keys tab).

## API Endpoints

Interactive Swagger docs are at `/docs` (ReDoc at `/redoc`, spec at
`/openapi.json`) when the backend is running. By default they document **only
the public `/api/v1` endpoints**, so the docs can be shared without exposing the
admin/rater surface. To include the internal endpoints while developing, set
`APP__EXPOSE_INTERNAL_DOCS=true` in `backend/.env`. The full list below is for
contributors.

### Admin

- `POST /api/admin/auth/login` — issue HTTP-only admin cookie for allowlisted email
- `POST /api/admin/auth/logout` — clear admin cookie
- `GET /api/admin/platform-status` — check platform capabilities and Prolific mode
- `POST /api/admin/experiments` — create experiment
- `GET /api/admin/experiments` — list experiments
- `POST /api/admin/experiments/{id}/upload` — upload question CSV
- `GET /api/admin/experiments/{id}/uploads` — list uploads for experiment
- `GET /api/admin/experiments/{id}/stats` — experiment statistics
- `GET /api/admin/experiments/{id}/analytics` — rating analytics
- `GET /api/admin/experiments/{id}/feedback` — what raters wrote on the end-of-session feedback screen, with the latest AI summary
- `POST /api/admin/experiments/{id}/feedback/summary` — start writing a new AI summary of that feedback in the background (one LLM call over the non-preview responses; poll the GET; model and minimum response count under `[feedback_summary]` in `config.toml`)
- `GET /api/admin/experiments/{id}/export` — export ratings as CSV
- `POST /api/admin/experiments/{id}/prolific/pilot` — create the pilot round draft
- `POST /api/admin/experiments/{id}/launch` — create the pilot draft from a complete dataset card
- `GET /api/admin/experiments/{id}/launch/preview` — list the experiments that pilot would exclude
- `GET`/`PATCH /api/admin/datasets/{id}` — read or edit a dataset and its card
- `GET /api/admin/experiments/{id}/prolific/recommend` — calculate the next-round recommendation
- `GET /api/admin/experiments/{id}/prolific/rounds` — list Prolific rounds for the experiment
- `POST /api/admin/experiments/{id}/prolific/rounds` — create a follow-on round draft
- `POST /api/admin/experiments/{id}/prolific/rounds/{round_id}/publish` — publish an unpublished round
- `POST /api/admin/experiments/{id}/prolific/rounds/{round_id}/close` — close an active round
- `DELETE /api/admin/experiments/{id}` — delete experiment (+ Prolific study if linked)
- `GET /api/admin/api-keys` — list your programmatic API keys (masked)
- `POST /api/admin/api-keys` — mint a key (`scope`: `read` or `admin`); returns the full secret once
- `POST /api/admin/api-keys/{id}/regenerate` — rotate one of your keys' secret in place (someone else's key is a 404)
- `POST /api/admin/api-keys/{id}/revoke` — revoke one of your keys (soft; kept for audit)

### Programmatic API (`/api/v1`)

Read-only, versioned API for CLIs and inference pipelines. Authenticated with a
static bearer key (`Authorization: Bearer <key>`) instead of the browser cookie
the dashboard uses. See [Programmatic API](#programmatic-api-apiv1) for the auth
model and key management.

- `GET /api/v1/experiments` — list experiments for discovery; `ids` (repeatable) fetches a specific batch
- `GET /api/v1/experiments/{id}` — single experiment detail
- `GET /api/v1/experiments/{id}/ratings` — raw human ratings, paginated (`limit`/`offset`/`include_preview`, plus `total`)

### Rater

- `POST /api/raters/start` — start rating session
- `GET /api/raters/next-question` — get next question
- `POST /api/raters/submit` — submit a rating
- `GET /api/raters/session-status` — check session status
- `GET /api/raters/media/{digest}` — one question image, by the expiring URL `next-question` handed out (no session header; the URL is the credential)
- `POST /api/raters/end-session` — end session
- `POST /api/raters/assistance/start` — start an assistance session for a question; returns an `AssistanceStepResponse` with `session_id`, `type`, and `content`
- `POST /api/raters/assistance/advance` — advance a multi-turn assistance session; body: `{ session_id, human_input }`

Auth and session flow:
- Start requires `experiment_id`, `PROLIFIC_PID`, `STUDY_ID`, and `SESSION_ID`. Preview links should include placeholders for `STUDY_ID`/`SESSION_ID`.
- On `/raters/start`, the backend returns `rater_session_token`. The frontend stores this and sends `X‑Rater‑Session: <token>` for subsequent rater calls.
- Token shape: `v1.<payload>.<sig>` where payload is base64url JSON `{ rid, eid, iat, exp }` and `sig = HMAC‑SHA256(payload, RATER_SESSION_SECRET_KEY or APP_SECRET_KEY)`.
- The backend verifies signature and TTL, then binds the token’s `experiment_id` to the server‑side rater record to prevent cross‑experiment spoofing.

#### Rater session behavior (refresh, re‑entry)

- Prolific params remain in the URL. They are not considered secrets and are visible on the initial redirect from Prolific.
- The frontend persists the rater session in `sessionStorage` to survive accidental refreshes. On reload, the app restores the session from storage, validates it via `/raters/session-status`, and continues without requiring Prolific params again.
- Storage is cleared when the session completes or expires. If a stored token is expired, the app shows a “Session expired” message.
- Re‑entering via the Prolific link while the session is still active resumes the same rater server‑side and issues a fresh token. The new token expires when the *original* session does, so re‑entry cannot buy extra time. If the session has ended, `/raters/start` returns 403.
- Multiple browser tabs are not specially synchronized; the backend prevents duplicate ratings for the same question, but running in two tabs may be confusing and is not recommended.
- The timer does not auto‑submit. When the clock runs out the rater stops being served new questions, but the one already on screen stays put and can still be submitted for the length of the grace window (5 minutes by default) — the work was done, so it is kept. Past the grace window every rater endpoint returns 403.

The study description sent to Prolific is the researcher's markdown plus a generated time‑limit note (`with_session_note` in `services/admin/rounds.py`). It is appended on the way out, so editing a round's description cannot drop it, and the raw markdown stays in our DB unpolluted. The rater intro screen states the same thing in its own block and does **not** render the note twice — it reads the description straight from the DB rather than from the Prolific payload.

Operational note: all of a session's clocks — deadline, grace window, token TTL and the per‑question reservation — are derived from one duration in `backend/session_policy.py`, so they cannot drift apart.

---

## Rater terms

Rater-facing consent and debrief statements are not part of this repository: consent wording is each deploying organisation's responsibility. The backend reads them at runtime from a **terms source** named by `TERMS__SOURCE_URL`: a private GCS prefix (`gs://<bucket>/rater-terms`), an `https://` prefix (plain `http://` is refused), or a `file://` path relative to the backend directory. Never use a personal gcloud login for this. Layout:

```
manifest.json
consent/standard/v<N>.md
consent/warned/v<N>.md
debrief/v<N>.md
```

There are exactly three documents: the consent statement for ordinary studies, the consent statement for studies with a content warning, and the debrief shown at the end of a study that needs one. Which a study gets follows from its flags; nobody picks a document by hand. `manifest.json` says which version of each is current:

```json
{"documents": {"consent/standard": 1, "consent/warned": 1, "debrief": 1}}
```

Files may use the placeholders `{{study_name}}`, `{{session_length}}` and `{{content_warning_details}}`; anything else fails validation at read time. To change a statement, add a new version file and bump the manifest rather than editing a version in place. The reader lives in `backend/services/terms/`. With the source unset, raters are shown a placeholder statement saying consent has not been configured, and the Render predeploy check warns.

**Credentials for a `gs://` source.** The platform reads as its own service account, one of two ways:

- A service-account key file, named by `GOOGLE_APPLICATION_CREDENTIALS` (on Render: a secret file). This is what production uses.
- Keyless Workload Identity Federation: set `TERMS__GCS_WIF_AUDIENCE` to the provider's audience and, optionally, `TERMS__GCS_IMPERSONATE_SERVICE_ACCOUNT`. The host must leave an OIDC identity token in a file: Render writes one to `AWS_WEB_IDENTITY_TOKEN_FILE` once the service has `AWS_ROLE_ARN` set to any value (the ARN itself is unused, it only switches the token on); set `TERMS__GCS_WIF_TOKEN_FILE` on other hosts. This needs Render's managed OIDC, which is a paid-plan feature, so it is wired but not used today.

### Rater consent

Every rater agrees to the consent statement from the terms source before they see anything about a study (it comes before the intro screen). Study content endpoints refuse with 403 until then, so the screen cannot be skipped by calling the API directly. The agreement is recorded in `consent_records` with the Prolific ID, the time, the exact text shown (placeholders filled), and which source file and version it came from. With no terms source configured, raters see a placeholder statement saying so, recorded under the statement name `placeholder`. Preview runs start over, consent screen included, each time they restart. The session clock starts when the rater agrees, not when they open the link, so time spent reading the statement is not counted; the consent response carries the moved deadline and a reissued session token. Raters from before this feature have no record; reports should read that as "not recorded", never as declined. The ratings CSV export carries `rater_consent_version` ("standard v1") and `rater_consented_at`, and the analytics raters table shows the same.

### Study flags

An experiment's **Consent and content** section (on the instructions step) carries a set of study flags describing what raters are exposed to: `sensitive` (deeply personal or potentially distressing topics), `explicit` (graphic, violent, sexual or otherwise egregious material) and `deception` (raters are misled about some element of the study). Any combination is allowed. What each flag means is tabled once, in `backend/services/terms/flags.py`:

| Flag | Prolific `content_warnings` | Prescreener forced on every round | Consent statement | Debrief |
|---|---|---|---|---|
| `sensitive` | `sensitive` | harmful-content | warned | no |
| `explicit` | `explicit` | harmful-content | warned | no |
| `deception` | none | deception | standard | yes |

Sensitive or explicit studies require content-warning details, which go to Prolific as `content_warning_details`, are prepended to the study description, and are rendered into the warned consent statement (`{{content_warning_details}}`). Prolific accepts one content warning per study, so when both flags are set the stronger (`explicit`) is sent. A deception study ends on the debrief statement, with a manual link to Prolific instead of the automatic redirect, as Prolific requires.

The first publish pins the experiment's consent (and debrief) versions by copying them into `terms_statements`; raters of a running study always see the pinned text, whatever changes at the source later, and the section becomes read-only. Publishing is refused if the source is unreadable, a version file was edited in place after another experiment pinned it (bump the version instead), or the study has flags set and no terms source is configured. With no terms source, an unflagged study publishes with the placeholder statement and pins nothing.

## Supported Targets

- **Local runtime:** Docker Compose
- **Hosted deployment:** Render, via GitHub Actions + Render API (`scripts/deploy.sh`)

## License

MIT

