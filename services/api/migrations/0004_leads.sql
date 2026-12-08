-- GrowBiz 0004: durable job queue, lead discovery and enrichment.

-- Job queue shared by all modules. It holds only ids and small parameters, never
-- tenant content; workers claim rows with SKIP LOCKED and then do all tenant work
-- inside tenant_tx (RLS). Routes always filter by workspace_id when reading it.
CREATE TABLE job_queue (
  id            bigserial PRIMARY KEY,
  workspace_id  uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  kind          text NOT NULL,
  payload       jsonb NOT NULL DEFAULT '{}'::jsonb,
  priority      text NOT NULL DEFAULT 'normal' CHECK (priority IN ('critical', 'normal', 'background')),
  status        text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'done', 'failed')),
  attempts      int NOT NULL DEFAULT 0,
  max_attempts  int NOT NULL DEFAULT 5,
  defers        int NOT NULL DEFAULT 0,
  run_after     timestamptz NOT NULL DEFAULT now(),
  locked_at     timestamptz,
  last_error    text,
  created_at    timestamptz NOT NULL DEFAULT now(),
  finished_at   timestamptz
);
CREATE INDEX job_queue_due ON job_queue(run_after) WHERE status = 'queued';
CREATE INDEX job_queue_running ON job_queue(locked_at) WHERE status = 'running';
CREATE INDEX ON job_queue(workspace_id, created_at DESC);
GRANT SELECT, INSERT, UPDATE, DELETE ON job_queue TO growbiz_app;
GRANT USAGE ON SEQUENCE job_queue_id_seq TO growbiz_app;

CREATE TABLE lead_searches (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id  uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  name          text NOT NULL,
  criteria      jsonb NOT NULL,
  status        text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'done', 'failed')),
  result_count  int NOT NULL DEFAULT 0,
  error         text,
  created_by    uuid REFERENCES users(id) ON DELETE SET NULL,
  created_at    timestamptz NOT NULL DEFAULT now(),
  finished_at   timestamptz
);
CREATE INDEX ON lead_searches(workspace_id, created_at DESC);

CREATE TABLE lead_candidates (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id    uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  search_id       uuid REFERENCES lead_searches(id) ON DELETE SET NULL,
  name            text NOT NULL,
  domain          citext,
  website         text,
  country         text,
  description     text,
  source          text NOT NULL,
  source_url      text,
  score           int NOT NULL DEFAULT 0,
  score_reasons   jsonb NOT NULL DEFAULT '[]'::jsonb,
  status          text NOT NULL DEFAULT 'new' CHECK (status IN ('new', 'accepted', 'rejected')),
  enrich_status   text NOT NULL DEFAULT 'none' CHECK (enrich_status IN ('none', 'queued', 'done', 'blocked', 'failed')),
  enrichment      jsonb NOT NULL DEFAULT '{}'::jsonb,
  enriched_at     timestamptz,
  crm_company_id  uuid REFERENCES crm_companies(id) ON DELETE SET NULL,
  created_at      timestamptz NOT NULL DEFAULT now(),
  updated_at      timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX lead_candidates_domain_uq ON lead_candidates(workspace_id, domain) WHERE domain IS NOT NULL;
CREATE INDEX ON lead_candidates(workspace_id, status, score DESC);
CREATE INDEX ON lead_candidates(search_id);

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['lead_searches', 'lead_candidates'] LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format(
      'CREATE POLICY tenant_isolation ON %I USING (workspace_id = app_workspace_id()) '
      'WITH CHECK (workspace_id = app_workspace_id())', t);
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I TO growbiz_app', t);
  END LOOP;
END $$;

CREATE OR REPLACE FUNCTION leads_same_workspace() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE ref record; ok int;
BEGIN
  FOR ref IN SELECT * FROM (VALUES ('search_id', 'lead_searches'), ('crm_company_id', 'crm_companies')) AS v(col, tbl)
  LOOP
    IF (to_jsonb(NEW) ->> ref.col) IS NOT NULL THEN
      ok := NULL;
      EXECUTE format('SELECT 1 FROM %I WHERE id = $1 AND workspace_id = $2', ref.tbl)
        INTO ok USING (to_jsonb(NEW) ->> ref.col)::uuid, NEW.workspace_id;
      IF ok IS NULL THEN
        RAISE EXCEPTION '% does not belong to this workspace', ref.col USING ERRCODE = '23503';
      END IF;
    END IF;
  END LOOP;
  RETURN NEW;
END $$;
CREATE TRIGGER same_ws BEFORE INSERT OR UPDATE ON lead_candidates FOR EACH ROW EXECUTE FUNCTION leads_same_workspace();

-- Enrichment results on CRM companies (public business data with per-field source URLs).
ALTER TABLE crm_companies ADD COLUMN enrichment jsonb NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE crm_companies ADD COLUMN enriched_at timestamptz;
