# GrowBiz — AI Growth Operating System

AI-first, multi-tenant Sales, Marketing and Growth SaaS. Phase 1 wedge: Indian manufacturers and exporters selling over WhatsApp and email.

- `docs/BLUEPRINT.md` — discovery, PRD, SRS, architecture, data model, roadmap.
- `services/api/app/llm/` — LLM Gateway: many free LLMs, automatic switching when one is exhausted, priority reservation.

## Run the gateway tests
```bash
cd services/api
pip install -r requirements.txt
pytest -q
```

## Configure LLM keys
Copy `.env.example` to `.env` and add whichever free keys you have. Providers without a key are skipped automatically. Reorder or add providers in `services/api/app/llm/providers.yaml`.
