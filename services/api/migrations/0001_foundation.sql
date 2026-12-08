-- GrowBiz 0001: identity, tenancy, roles, row-level security foundation.
-- Run by the database OWNER role. The application connects as `growbiz_app`,
-- which is not the owner, so FORCE ROW LEVEL SECURITY always applies to it.

CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE EXTENSION IF NOT EXISTS citext;
CREATE EXTENSION IF NOT EXISTS vector;

-- Helper: the workspace the current transaction is scoped to (set by the API
-- with SET LOCAL app.workspace_id). NULL when unset, so policies deny by default.
CREATE OR REPLACE FUNCTION app_workspace_id() RETURNS uuid
LANGUAGE sql STABLE AS $$
  SELECT NULLIF(current_setting('app.workspace_id', true), '')::uuid
$$;

-- ---------------------------------------------------------------------------
-- Identity layer (global; accessed only through identity/workspace services)
-- ---------------------------------------------------------------------------
CREATE TABLE users (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  email          citext UNIQUE NOT NULL,
  name           text NOT NULL,
  password_hash  text NOT NULL,
  locale         text NOT NULL DEFAULT 'en',
  is_active      boolean NOT NULL DEFAULT true,
  failed_logins  int NOT NULL DEFAULT 0,
  locked_until   timestamptz,
  created_at     timestamptz NOT NULL DEFAULT now(),
  last_login_at  timestamptz
);

CREATE TABLE organizations (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name        text NOT NULL,
  type        text NOT NULL CHECK (type IN ('business', 'agency')),
  country     text NOT NULL DEFAULT 'IN',
  plan_id     text NOT NULL DEFAULT 'free',
  created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE workspaces (
  id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  org_id               uuid NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
  parent_workspace_id  uuid REFERENCES workspaces(id) ON DELETE CASCADE, -- agency -> client
  name                 text NOT NULL,
  kind                 text NOT NULL CHECK (kind IN ('primary', 'client')),
  industry_pack        text NOT NULL DEFAULT 'general',
  locale               text NOT NULL DEFAULT 'en',
  timezone             text NOT NULL DEFAULT 'Asia/Kolkata',
  created_at           timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ON workspaces(org_id);
CREATE INDEX ON workspaces(parent_workspace_id);

CREATE TABLE memberships (
  user_id       uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  workspace_id  uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  role          text NOT NULL CHECK (role IN ('owner', 'admin', 'manager', 'agent', 'viewer')),
  created_at    timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (user_id, workspace_id)
);
CREATE INDEX ON memberships(workspace_id);

CREATE TABLE invitations (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id  uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  email         citext NOT NULL,
  role          text NOT NULL CHECK (role IN ('admin', 'manager', 'agent', 'viewer')),
  token_hash    text UNIQUE NOT NULL,
  invited_by    uuid NOT NULL REFERENCES users(id),
  expires_at    timestamptz NOT NULL,
  accepted_at   timestamptz,
  created_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE refresh_tokens (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id     uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  token_hash  text UNIQUE NOT NULL,
  expires_at  timestamptz NOT NULL,
  revoked_at  timestamptz,
  created_at  timestamptz NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------------------
-- Workspace-scoped business data: EVERY table here has workspace_id + RLS.
-- New modules (CRM, inbox, campaigns...) follow exactly this pattern.
-- ---------------------------------------------------------------------------
CREATE TABLE workspace_settings (
  workspace_id  uuid PRIMARY KEY REFERENCES workspaces(id) ON DELETE CASCADE,
  settings      jsonb NOT NULL DEFAULT '{}'::jsonb,
  updated_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE audit_log (
  id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  workspace_id  uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  actor_type    text NOT NULL CHECK (actor_type IN ('user', 'agent', 'system')),
  actor_id      text,
  action        text NOT NULL,
  target        text,
  detail        jsonb NOT NULL DEFAULT '{}'::jsonb,
  ip            inet,
  created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ON audit_log(workspace_id, created_at DESC);

CREATE TABLE usage_records (
  id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  workspace_id  uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  meter         text NOT NULL,      -- llm_tokens, messages, enrichments, ai_actions
  quantity      numeric NOT NULL,
  detail        jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ON usage_records(workspace_id, meter, created_at);

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['workspace_settings', 'audit_log', 'usage_records'] LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format(
      'CREATE POLICY tenant_isolation ON %I USING (workspace_id = app_workspace_id()) '
      'WITH CHECK (workspace_id = app_workspace_id())', t);
  END LOOP;
END $$;

-- Audit log is append-only for the app.
GRANT USAGE ON SCHEMA public TO growbiz_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON users, organizations, workspaces, memberships,
  invitations, refresh_tokens, workspace_settings, usage_records TO growbiz_app;
GRANT SELECT, INSERT ON audit_log TO growbiz_app;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO growbiz_app;
