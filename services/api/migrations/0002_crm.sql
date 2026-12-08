-- GrowBiz 0002: CRM core. Every table is workspace-scoped with FORCE RLS.
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TABLE crm_companies (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id   uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  name           text NOT NULL,
  domain         citext,
  industry       text,
  country        text,
  city           text,
  gstin          text,          -- India GST id; also usable for IEC/VAT later via custom fields
  phone          text,
  website        text,
  size_band      text,
  owner_user_id  uuid REFERENCES users(id) ON DELETE SET NULL,
  tags           text[] NOT NULL DEFAULT '{}',
  custom         jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at     timestamptz NOT NULL DEFAULT now(),
  updated_at     timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX crm_companies_domain_uq ON crm_companies(workspace_id, domain) WHERE domain IS NOT NULL;
CREATE INDEX crm_companies_name_trgm ON crm_companies USING gin (name gin_trgm_ops);
CREATE INDEX ON crm_companies(workspace_id, created_at DESC);

CREATE TABLE crm_contacts (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id   uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  company_id     uuid REFERENCES crm_companies(id) ON DELETE SET NULL,
  first_name     text NOT NULL,
  last_name      text,
  email          citext,
  phone          text,          -- E.164
  whatsapp_opt_in boolean NOT NULL DEFAULT false,
  email_opt_out  boolean NOT NULL DEFAULT false,
  title          text,
  language       text NOT NULL DEFAULT 'en',
  lifecycle      text NOT NULL DEFAULT 'lead' CHECK (lifecycle IN ('lead', 'prospect', 'customer', 'partner', 'lost')),
  source         text,
  owner_user_id  uuid REFERENCES users(id) ON DELETE SET NULL,
  tags           text[] NOT NULL DEFAULT '{}',
  custom         jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at     timestamptz NOT NULL DEFAULT now(),
  updated_at     timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX crm_contacts_email_uq ON crm_contacts(workspace_id, email) WHERE email IS NOT NULL;
CREATE UNIQUE INDEX crm_contacts_phone_uq ON crm_contacts(workspace_id, phone) WHERE phone IS NOT NULL;
CREATE INDEX crm_contacts_name_trgm ON crm_contacts USING gin ((first_name || ' ' || coalesce(last_name, '')) gin_trgm_ops);
CREATE INDEX ON crm_contacts(workspace_id, lifecycle, created_at DESC);
CREATE INDEX ON crm_contacts(company_id);

CREATE TABLE crm_pipelines (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id  uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  name          text NOT NULL,
  is_default    boolean NOT NULL DEFAULT false,
  created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX crm_pipelines_default_uq ON crm_pipelines(workspace_id) WHERE is_default;

CREATE TABLE crm_stages (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id  uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  pipeline_id   uuid NOT NULL REFERENCES crm_pipelines(id) ON DELETE CASCADE,
  name          text NOT NULL,
  position      int NOT NULL,
  kind          text NOT NULL DEFAULT 'open' CHECK (kind IN ('open', 'won', 'lost')),
  probability   int NOT NULL DEFAULT 0 CHECK (probability BETWEEN 0 AND 100),
  UNIQUE (pipeline_id, position)
);

CREATE TABLE crm_deals (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id    uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  title           text NOT NULL,
  pipeline_id     uuid NOT NULL REFERENCES crm_pipelines(id),
  stage_id        uuid NOT NULL REFERENCES crm_stages(id),
  company_id      uuid REFERENCES crm_companies(id) ON DELETE SET NULL,
  contact_id      uuid REFERENCES crm_contacts(id) ON DELETE SET NULL,
  value           numeric(16, 2) NOT NULL DEFAULT 0 CHECK (value >= 0),
  currency        char(3) NOT NULL DEFAULT 'INR',
  status          text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'won', 'lost')),
  lost_reason     text,
  expected_close  date,
  closed_at       timestamptz,
  owner_user_id   uuid REFERENCES users(id) ON DELETE SET NULL,
  custom          jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at      timestamptz NOT NULL DEFAULT now(),
  updated_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ON crm_deals(workspace_id, pipeline_id, stage_id);
CREATE INDEX ON crm_deals(company_id);
CREATE INDEX ON crm_deals(contact_id);

CREATE TABLE crm_activities (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id   uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  type           text NOT NULL CHECK (type IN ('note', 'call', 'email', 'whatsapp', 'meeting', 'task', 'system')),
  subject        text,
  body           text,
  contact_id     uuid REFERENCES crm_contacts(id) ON DELETE CASCADE,
  company_id     uuid REFERENCES crm_companies(id) ON DELETE CASCADE,
  deal_id        uuid REFERENCES crm_deals(id) ON DELETE CASCADE,
  due_at         timestamptz,
  done_at        timestamptz,
  assignee_id    uuid REFERENCES users(id) ON DELETE SET NULL,
  actor_type     text NOT NULL DEFAULT 'user' CHECK (actor_type IN ('user', 'agent', 'system')),
  actor_id       text,
  created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ON crm_activities(workspace_id, contact_id, created_at DESC);
CREATE INDEX ON crm_activities(workspace_id, deal_id, created_at DESC);
CREATE INDEX ON crm_activities(workspace_id, company_id, created_at DESC);
CREATE INDEX crm_open_tasks ON crm_activities(workspace_id, assignee_id, due_at) WHERE type = 'task' AND done_at IS NULL;

CREATE TABLE crm_field_defs (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id  uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  entity        text NOT NULL CHECK (entity IN ('company', 'contact', 'deal')),
  key           text NOT NULL CHECK (key ~ '^[a-z][a-z0-9_]{0,39}$'),
  label         text NOT NULL,
  type          text NOT NULL CHECK (type IN ('text', 'number', 'date', 'boolean', 'select')),
  options       text[] NOT NULL DEFAULT '{}',
  required      boolean NOT NULL DEFAULT false,
  UNIQUE (workspace_id, entity, key)
);

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['crm_companies', 'crm_contacts', 'crm_pipelines', 'crm_stages', 'crm_deals', 'crm_activities', 'crm_field_defs'] LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format(
      'CREATE POLICY tenant_isolation ON %I USING (workspace_id = app_workspace_id()) '
      'WITH CHECK (workspace_id = app_workspace_id())', t);
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I TO growbiz_app', t);
  END LOOP;
END $$;

-- Cross-tenant reference guard: a row may only point at parents in its own workspace.
-- RLS already hides other tenants' rows from SELECT, but FK checks bypass RLS, so we
-- enforce same-workspace references explicitly.
CREATE OR REPLACE FUNCTION crm_same_workspace() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE ref record; ok int;
BEGIN
  FOR ref IN SELECT * FROM (VALUES
      ('company_id', 'crm_companies'), ('contact_id', 'crm_contacts'), ('deal_id', 'crm_deals'),
      ('pipeline_id', 'crm_pipelines'), ('stage_id', 'crm_stages')) AS v(col, tbl)
  LOOP
    IF to_jsonb(NEW) ? ref.col AND (to_jsonb(NEW) ->> ref.col) IS NOT NULL THEN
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

CREATE TRIGGER same_ws BEFORE INSERT OR UPDATE ON crm_contacts FOR EACH ROW EXECUTE FUNCTION crm_same_workspace();
CREATE TRIGGER same_ws BEFORE INSERT OR UPDATE ON crm_stages FOR EACH ROW EXECUTE FUNCTION crm_same_workspace();
CREATE TRIGGER same_ws BEFORE INSERT OR UPDATE ON crm_deals FOR EACH ROW EXECUTE FUNCTION crm_same_workspace();
CREATE TRIGGER same_ws BEFORE INSERT OR UPDATE ON crm_activities FOR EACH ROW EXECUTE FUNCTION crm_same_workspace();
