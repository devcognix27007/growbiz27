# GrowBiz — AI Growth Operating System

AI-first, multi-tenant Sales, Marketing and Growth SaaS. Phase 1 wedge: Indian manufacturers and exporters selling over WhatsApp and email.

## What's built
| Area | Status |
|---|---|
| Blueprint (PRD, SRS, architecture, DB, roadmap) | `docs/BLUEPRINT.md`, `docs/GrowBiz-Blueprint.pdf` |
| LLM Gateway: many free LLMs, auto-switch when exhausted, priority reservation | `services/api/app/llm/` |
| Phase 0 foundation: sign-up/login, lockout, rotating refresh tokens, companies + agencies, client workspaces, 5 roles, invitations, audit log, usage meter, Postgres row-level security | `services/api/app/` |
| CRM: companies, contacts (lead to customer), export-style pipeline, deals board with forecast, notes and tasks, custom fields, CSV import with duplicate check, Indian phone normalisation | `services/api/app/modules/crm/` |
| Inbox: WhatsApp Cloud API + email (SMTP out, inbound webhook), auto-creates leads, 24-hour window + template rules, STOP opt-out, AI reply drafts with approval, admin-gated auto-reply, sandbox mode | `services/api/app/modules/inbox/` |
| CI: lint, tests (incl. tenant isolation), code + dependency security scans | `.github/workflows/ci.yml` |

## Run locally
```bash
cp .env.example .env          # set JWT_SECRET (and any free LLM keys)
docker compose up --build     # API docs at http://localhost:8000/docs
```

## Tests
```bash
cd services/api
pip install -r requirements-dev.txt
TEST_ADMIN_DATABASE_URL=postgresql://postgres@localhost:5432/postgres pytest -q
```

## Architecture rules
- Every workspace-scoped table has `workspace_id` + `FORCE ROW LEVEL SECURITY`; the API connects as a non-owner role and scopes each transaction with `db.tenant_tx(workspace_id)`.
- Modules live in `services/api/app/modules/<name>` and are enabled in `app/modules/__init__.py`. They talk via `app.core.events`, never each other's tables.
- Permissions are registered per module in `app.core.permissions`.
- LLM providers are configured in `providers.yaml`; reorder or add without code changes.

## API (Phase 0)
`POST /auth/register` · `POST /auth/login` · `POST /auth/refresh` · `POST /auth/logout` · `GET /auth/me` ·
`GET /workspaces/{id}` · `PUT /workspaces/{id}/settings` · `POST /workspaces/{id}/clients` ·
`GET|PATCH|DELETE /workspaces/{id}/members[/{user_id}]` · `POST /workspaces/{id}/invitations` · `POST /invitations/accept` ·
`GET /workspaces/{id}/audit` · `GET /workspaces/{id}/usage` · `GET /llm/status` · `GET /health`

## API (CRM) — under `/workspaces/{id}/crm`
`/companies` · `/contacts` (search, lifecycle, tag filters) · `/pipelines` · `/deals` · `/deals/board` · `/activities` · `/tasks` · `/fields` · `/import/contacts` (CSV)

## API (Inbox)
`/workspaces/{id}/inbox/channels` · `/inbox/conversations` · `/inbox/conversations/{cid}/messages` · `/inbox/conversations/{cid}/ai-draft` ·
`/inbox/messages/{mid}/approve|discard` · webhooks: `GET|POST /webhooks/whatsapp`, `POST /webhooks/email/{token}`

### Connecting WhatsApp (live)
1. In your company's Meta Business account, create a WhatsApp app and add your number.
2. Set `WHATSAPP_APP_SECRET`, `WHATSAPP_VERIFY_TOKEN` and a token secret (e.g. `WA_TOKEN_MAIN`) in the vault/env.
3. Webhook URL: `https://<api-domain>/webhooks/whatsapp`, verify token as above, subscribe to `messages`.
4. Create the channel: `{"type":"whatsapp","mode":"live","address":"<phone_number_id>","secret_ref":"WA_TOKEN_MAIN"}`.

## Web app (`apps/web`)
Next.js 15 (App Router, TypeScript). Screens: sign in / sign up, Inbox (WhatsApp + email threads, AI drafts to approve or edit, AI mode per conversation, 24-hour window with template fallback), Contacts (search, stages, add, CSV import), Pipeline (stage board, forecast, lost reasons), Settings (business profile the AI uses, auto-reply switch, channels, monthly usage). Agency users switch client workspaces from the sidebar.

Security: the refresh token lives only in an httpOnly, SameSite=Strict cookie scoped to `/api/auth` (Next.js server route), with an origin check; the 15-minute access token stays in memory. Security headers (HSTS, frame deny, nosniff) on every page.

Run locally: `cd apps/web && npm install && npm run dev` (API on :8000), or `docker compose up` for db + api + web.

## Lead discovery and enrichment (`app/modules/leads`)
- Ideal customer profile per workspace (keywords, countries, buyer types, exclusions) drives an explainable 0-100 fit score; every point has a reason.
- Searches run on the worker across free search sources with automatic fallback (SearXNG self-hosted, Brave, Serper, Tavily). Marketplaces, directories and social networks are skipped; companies already in leads or CRM are not rediscovered.
- Enrichment reads only the company's own public website: homepage, English version for multilingual sites, contact and imprint pages. It extracts business emails (incl. obfuscated "info (at) x.de"), phones, WhatsApp links and company social profiles, keeps the source URL of each detail, guesses the country from phone codes or the domain, and adds an AI summary at background priority (deferred and re-queued when free AI capacity is low).
- Safety: SSRF protection (public IPs only, re-checked on every redirect), robots.txt respected, size and time limits, honest User-Agent.
- "Add to CRM" creates the company and its contacts with `whatsapp_opt_in=false`, so outreach still needs consent.
- Durable job queue (`app/core/jobs.py`, `python -m app.worker`): priority critical > normal > background, retries with backoff, deferral without using attempts. Inbox auto-replies now run on it at critical priority.
