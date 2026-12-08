---
title: "GrowBiz -- AI Growth Operating System"
subtitle: "Product Blueprint v0.1: Discovery, PRD, Architecture, Data Model, Roadmap"
date: "8 December 2026"
---

# 1. Product discovery

## 1.1 Vision
One AI-first platform that finds customers, talks to them, closes deals and markets the business -- for any business type, anywhere -- with AI agents doing the routine work inside limits the owner sets.

## 1.2 Launch wedge (Phase 1 customer)
**Indian manufacturers and exporters (SMEs) who sell over WhatsApp and email.**

Why this wedge first:

- WhatsApp is the primary sales channel for Indian SMEs; few CRMs are WhatsApp-native and AI-driven.
- Exporters need lead discovery abroad (importers, distributors) plus multilingual outreach -- a sharp, paid pain.
- Same core serves distributors and service providers next with configuration, not rewrites.

## 1.3 Personas
| Persona | Job to be done | Key screens |
|---|---|---|
| Owner / MD | See pipeline, revenue, what the AI did today | Command Center, Approvals |
| Sales executive | Work leads, reply on WhatsApp, follow up | Inbox, Pipeline, Lead view |
| Marketing manager | Run campaigns and ads, track ROI | Campaigns, Ads, Analytics |
| Agency admin | Manage many client workspaces | Agency console, client switcher |
| Platform admin (us) | Tenants, plans, usage, abuse | Super-admin |

## 1.4 Success metrics (first 6 months after launch)
- Time-to-first-lead under 10 minutes after signup.
- Weekly active workspaces / paying workspaces.
- Replies handled by AI without human edit (%).
- Lead-to-deal conversion lift vs. customer's baseline.
- LLM cost per active workspace (target: near zero on free tiers at small scale).

# 2. PRD -- modules and requirements

Each module is a self-contained package with its own API routes, tables, events and permissions. Modules talk through the event bus, never through each other's tables. This is what lets new industries, agents and integrations plug in without rewriting the core.

| # | Module | Phase | Must do |
|---|-------------|---|---------------------------------------------------|
| M1 | Tenancy & Workspaces | 1 | Orgs, workspaces, agency -> client workspaces, roles (Owner, Admin, Manager, Agent, Viewer), invitations, SSO later |
| M2 | Identity & Security | 1 | Email/OTP + Google login, 2FA, RBAC + per-record ACL, audit log, encrypted secrets vault |
| M3 | CRM Core | 1 | Companies, contacts, leads, deals, pipelines & stages, tasks, notes, custom fields, import/export CSV |
| M4 | Unified Inbox | 1 | WhatsApp Cloud API + email (Gmail/Outlook/IMAP-SMTP) in one thread per contact, templates, assignment |
| M5 | Lead Discovery | 1 | Search by industry, product (HS code), country, size; sources: public web, Google Maps/Places, trade directories, user uploads |
| M6 | Enrichment | 1 | Fill company website, size, products, emails, phones, socials; dedupe; confidence score; source tracking |
| M7 | AI Outreach | 1 | AI-written personalised sequences (WhatsApp + email), multilingual, A/B variants, follow-ups, reply detection |
| M8 | Agent Orchestrator | 1 | Planner -> researcher -> writer -> executor -> validator agents; tool registry; policy engine; approvals |
| M9 | LLM Gateway | 1 | Multiple free LLMs, auto-switch on exhaustion, priority reservation, per-tenant metering (**built**) |
| M10 | Billing | 1 | Plans + usage credits (messages, enrichments, AI actions), Razorpay (India) + Stripe (global), invoices with GST |
| M11 | Analytics | 2 | Funnel, channel ROI, agent activity, rep performance, scheduled reports |
| M12 | Marketing & Ads | 2 | Campaign planner, content generation, Meta/Google Ads connect, budget guardrails, performance sync |
| M13 | Business Intelligence | 2 | Market sizing, competitor watch, buyer intent signals, weekly AI briefing |
| M14 | Industry Packs | 2+ | Config bundles per vertical (fields, pipelines, prompts, sources): Exporter, Manufacturer, Distributor, Agency, Services |
| M15 | Marketplace & API | 3 | Public REST API, webhooks, Zapier/Make, third-party agent plug-ins |

## 2.1 AI autonomy -- guardrails (non-negotiable)
Every agent action passes the **Policy Engine** before execution:

- **Permissions:** which tools each agent may call per workspace (e.g. "may send WhatsApp to existing contacts only").
- **Spend limits:** daily/monthly caps on ad spend, paid enrichment, paid LLM tokens; hard stop at cap.
- **Communication policy:** quiet hours by recipient timezone, max messages per contact per week, opt-out honoured instantly, WhatsApp template rules, DND/consent records.
- **Approval rules:** actions above a threshold (new campaign, ad budget change, first message to a new segment, any discount offer) go to an approval queue for a human tap.
- **Validation:** a validator agent checks output (facts, tone, language, policy) before send; failures loop back once, then escalate.
- **Full audit trail:** every plan, tool call, input, output and approval is logged and replayable.

Agent loop: *Goal -> Plan -> Research -> Execute tools -> Validate -> Follow up -> Report -> Learn* (feedback from outcomes updates prompts and playbooks per workspace).

# 3. SRS -- non-functional requirements
| Area | Requirement |
|---|---|
| Availability | 99.9% monthly for API and inbox |
| Performance | p95 API < 300 ms (non-AI); WhatsApp inbound to AI reply < 15 s |
| Scale | Design for 100k workspaces, 1B messages; horizontal scaling of API and workers |
| Security | OWASP ASVS L2, TLS 1.2+, AES-256 at rest, secrets in vault, tenant isolation via Postgres Row-Level Security, least privilege |
| Privacy | India DPDP Act 2023 and GDPR ready: consent records, data export, deletion, data residency option |
| Multilingual | UI i18n (English, Hindi, Kannada, Marathi first); AI content in any language the model supports |
| Observability | Structured logs, traces, metrics, LLM cost dashboard, alerting |
| Recoverability | Daily backups + point-in-time recovery; RPO 15 min, RTO 4 h |

# 4. Technical architecture

## 4.1 Stack (chosen for free/cheap start and global scale)
| Layer | Choice | Why |
|---|---|---|
| Web app | Next.js (React, TypeScript), Tailwind, shadcn/ui | Fast, SEO for marketing site, huge talent pool |
| API | Python FastAPI | Best AI/agent ecosystem, async, typed |
| Workers | Python workers on Redis queues (arq) | Agents, enrichment, outreach run off the request path |
| Database | PostgreSQL 16 + pgvector | One DB for CRM, events and AI memory; RLS for tenancy |
| Cache / queue | Redis | Queues, rate limits, sessions |
| Files | S3-compatible storage (Cloudflare R2 / AWS S3) | Cheap, portable |
| LLMs | LLM Gateway over Groq, Gemini, Cerebras, Mistral, OpenRouter, GitHub Models, local Ollama | Free tiers with automatic switching |
| Auth | Self-hosted (FastAPI + JWT + OTP) or Supabase Auth | Stays under your control |
| Hosting start | Single VPS or Railway/Render free-low tiers + Supabase/Neon Postgres | Near-zero cost |
| Hosting scale | Docker -> Kubernetes on AWS/GCP | When revenue justifies it |
| CI/CD | GitHub Actions | Tests, security scan, deploy to staging/prod |

## 4.2 System diagram (logical)
```
 Users (web/mobile) --> Next.js --> FastAPI (REST + WebSocket)
                                      |
     WhatsApp Cloud API / Email --> Webhook ingest --> Event bus (Redis Streams)
                                      |                     |
                               Policy Engine <---- Agent Orchestrator (workers)
                                      |                     |
                       Postgres (RLS per tenant) <-- Tools: discovery, enrichment,
                        + pgvector memory              outreach, ads, CRM
                                      |                     |
                               Billing/metering <---- LLM Gateway --> free LLMs (auto-switch)
```

## 4.3 Modularity rules
1. Each module = folder `services/api/app/modules/<name>` with `routes.py`, `models.py`, `events.py`, `tools.py`, `permissions.py`.
2. Modules publish/subscribe to events (`lead.created`, `message.received`, `deal.stage_changed`), never import each other's internals.
3. AI agents only act through registered **tools**; each tool declares its permission scope and cost, so the Policy Engine can gate it.
4. Integrations are adapters behind interfaces (`MessagingChannel`, `EnrichmentSource`, `AdsPlatform`, `LLMProvider`, `PaymentGateway`). Adding one = one new adapter file + config.
5. Industry Packs are data (JSON/YAML), not code.

## 4.4 LLM Gateway (built and tested)
- One `chat()` call; providers listed in `providers.yaml` in priority order.
- On rate limit, quota exhaustion, outage, timeout or bad key, the provider is parked on a cooldown and the same request goes to the next provider automatically.
- **Priority when exhausted:** requests are `critical` (customer replies), `normal` (user actions) or `background` (enrichment, research). Scarce providers are reserved for higher priorities; when free capacity runs low, background jobs pause and re-queue while customer replies keep flowing. Local Ollama is the unlimited last resort.
- Usage hook meters tokens per tenant for billing and cost dashboards.
- Add or reorder providers by editing config -- no code changes.

# 5. Database architecture (core tables)
All tenant tables carry `workspace_id` with Row-Level Security enforcing isolation.

| Table | Key columns |
|---|---|
| organizations | id, name, type (business/agency), country, plan_id |
| workspaces | id, org_id, parent_workspace_id (agency -> client), name, locale, timezone |
| users / memberships | user_id, workspace_id, role |
| companies | id, workspace_id, name, domain, country, industry, hs_codes[], size, source, enrichment_score |
| contacts | id, workspace_id, company_id, name, email, phone_e164, whatsapp_opt_in, consent_at, language |
| leads | id, workspace_id, contact_id, status, score, owner_id, source |
| pipelines / stages | id, workspace_id, name, order, probability |
| deals | id, workspace_id, company_id, stage_id, value, currency, expected_close |
| conversations / messages | id, workspace_id, contact_id, channel, direction, body, template_id, status, ai_generated |
| sequences / sequence_steps / enrollments | outreach cadences and per-contact state |
| campaigns / ad_accounts / ad_metrics | marketing and ads |
| agents / agent_runs / agent_steps | goal, plan, tool calls, inputs, outputs, cost, status |
| policies / approvals | workspace rules, pending human approvals |
| events | append-only domain event log |
| usage_records | workspace_id, meter (messages, enrichments, llm_tokens, ai_actions), qty, period |
| subscriptions / invoices | billing state with Razorpay/Stripe ids |
| audit_log | actor, action, target, before/after, ip, at |
| embeddings | workspace_id, owner_type, owner_id, vector (pgvector) |

# 6. Delivery roadmap
| Phase | Scope | Outcome |
|---|---|---|
| 0 -- Foundation | Repo, CI, LLM Gateway (done), auth, tenancy, RLS, design system, Figma | Skeleton anyone can log in to |
| 1 -- MVP (exporter wedge) | CRM, WhatsApp + email inbox, lead discovery, enrichment, AI outreach, agent orchestrator with policies/approvals, billing | First paying exporters |
| 2 -- Growth | Analytics, marketing & ads, BI briefings, industry packs (manufacturer, distributor, agency) | Expand verticals |
| 3 -- Scale | Public API, marketplace, enterprise SSO/SAML, data residency, K8s, SOC 2 readiness | Global and enterprise |

Each module ships with: API + UI, unit + integration tests, security checks (SAST, dependency scan), docs, staging deploy, then production.

# 7. Ownership & control checklist
All of these must be created **in your company's name**, with you as owner/admin:

- GitHub organisation and repository (growbiz27 -- done).
- Domain and DNS (Cloudflare).
- Cloud/hosting accounts, database, object storage.
- Meta Business Manager + WhatsApp Business Account.
- LLM provider keys (Groq, Google AI Studio, Cerebras, Mistral, OpenRouter, GitHub).
- Razorpay and Stripe accounts.
- Email sending domain (SPF, DKIM, DMARC).

Keys live only in your secrets vault / environment, never in code.

# 8. Decisions needed from you
1. Final brand name (GrowBiz is the working name).
2. Launch pricing in INR (suggested: free tier + three paid plans + usage credits).
3. Hosting start: single VPS vs. managed free tiers.
