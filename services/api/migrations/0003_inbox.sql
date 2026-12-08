-- GrowBiz 0003: unified inbox (WhatsApp + email), communication policy, AI drafts.

CREATE TABLE inbox_channels (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id   uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  type           text NOT NULL CHECK (type IN ('whatsapp', 'email')),
  name           text NOT NULL,
  mode           text NOT NULL DEFAULT 'sandbox' CHECK (mode IN ('sandbox', 'live')),
  -- Routing address: WhatsApp phone_number_id, or the inbound email address.
  address        text NOT NULL,
  -- Non-secret settings (from_name, smtp_host, smtp_port, waba_id...).
  config         jsonb NOT NULL DEFAULT '{}'::jsonb,
  -- Name of the secret in the env/vault holding the token or SMTP password.
  -- The secret value itself is NEVER stored in the database.
  secret_ref     text,
  inbound_token_hash text,  -- email inbound webhook token (sha256)
  is_active      boolean NOT NULL DEFAULT true,
  created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX inbox_channels_addr_uq ON inbox_channels(workspace_id, type, address);

CREATE TABLE inbox_conversations (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id     uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  channel_id       uuid NOT NULL REFERENCES inbox_channels(id) ON DELETE CASCADE,
  contact_id       uuid NOT NULL REFERENCES crm_contacts(id) ON DELETE CASCADE,
  subject          text,
  status           text NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'pending', 'closed')),
  assignee_id      uuid REFERENCES users(id) ON DELETE SET NULL,
  ai_mode          text NOT NULL DEFAULT 'draft' CHECK (ai_mode IN ('off', 'draft', 'auto')),
  last_inbound_at  timestamptz,
  last_message_at  timestamptz NOT NULL DEFAULT now(),
  unread_count     int NOT NULL DEFAULT 0,
  created_at       timestamptz NOT NULL DEFAULT now(),
  UNIQUE (channel_id, contact_id)
);
CREATE INDEX ON inbox_conversations(workspace_id, status, last_message_at DESC);

CREATE TABLE inbox_messages (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id     uuid NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
  conversation_id  uuid NOT NULL REFERENCES inbox_conversations(id) ON DELETE CASCADE,
  direction        text NOT NULL CHECK (direction IN ('in', 'out')),
  kind             text NOT NULL DEFAULT 'text' CHECK (kind IN ('text', 'template', 'media', 'email')),
  subject          text,
  body             text NOT NULL DEFAULT '',
  template         jsonb,
  media            jsonb,
  external_id      text,
  status           text NOT NULL CHECK (status IN ('draft', 'queued', 'sent', 'delivered', 'read', 'failed', 'received', 'discarded')),
  error            text,
  actor_type       text NOT NULL DEFAULT 'user' CHECK (actor_type IN ('user', 'agent', 'system', 'contact')),
  actor_id         text,
  ai_generated     boolean NOT NULL DEFAULT false,
  ai_meta          jsonb,
  approved_by      uuid REFERENCES users(id) ON DELETE SET NULL,
  created_at       timestamptz NOT NULL DEFAULT now(),
  sent_at          timestamptz
);
CREATE UNIQUE INDEX inbox_messages_ext_uq ON inbox_messages(workspace_id, external_id) WHERE external_id IS NOT NULL;
CREATE INDEX ON inbox_messages(conversation_id, created_at);

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['inbox_channels', 'inbox_conversations', 'inbox_messages'] LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format(
      'CREATE POLICY tenant_isolation ON %I USING (workspace_id = app_workspace_id()) '
      'WITH CHECK (workspace_id = app_workspace_id())', t);
    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON %I TO growbiz_app', t);
  END LOOP;
END $$;

-- Extend the same-workspace guard to inbox references.
CREATE OR REPLACE FUNCTION inbox_same_workspace() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE ref record; ok int;
BEGIN
  FOR ref IN SELECT * FROM (VALUES
      ('channel_id', 'inbox_channels'), ('contact_id', 'crm_contacts'), ('conversation_id', 'inbox_conversations')) AS v(col, tbl)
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
CREATE TRIGGER same_ws BEFORE INSERT OR UPDATE ON inbox_conversations FOR EACH ROW EXECUTE FUNCTION inbox_same_workspace();
CREATE TRIGGER same_ws BEFORE INSERT OR UPDATE ON inbox_messages FOR EACH ROW EXECUTE FUNCTION inbox_same_workspace();

-- Webhook routing: a provider webhook arrives before we know the tenant. Routing keys
-- are mirrored into inbox_routes, a table WITHOUT RLS that the app role cannot read
-- directly. Two SECURITY DEFINER functions return only (workspace_id, channel_id)
-- for an exact key, so the app never needs to bypass RLS on tenant data.
CREATE TABLE inbox_routes (
  channel_id    uuid PRIMARY KEY REFERENCES inbox_channels(id) ON DELETE CASCADE,
  workspace_id  uuid NOT NULL,
  type          text NOT NULL,
  address       text NOT NULL,
  token_hash    text,
  is_active     boolean NOT NULL
);
CREATE UNIQUE INDEX inbox_routes_wa_uq ON inbox_routes(address) WHERE type = 'whatsapp' AND is_active;
CREATE INDEX ON inbox_routes(token_hash);
REVOKE ALL ON inbox_routes FROM PUBLIC;

CREATE OR REPLACE FUNCTION inbox_sync_route() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
BEGIN
  INSERT INTO inbox_routes(channel_id, workspace_id, type, address, token_hash, is_active)
  VALUES (NEW.id, NEW.workspace_id, NEW.type, NEW.address, NEW.inbound_token_hash, NEW.is_active)
  ON CONFLICT (channel_id) DO UPDATE SET address = EXCLUDED.address, token_hash = EXCLUDED.token_hash,
    is_active = EXCLUDED.is_active;
  RETURN NEW;
END $$;
CREATE TRIGGER sync_route AFTER INSERT OR UPDATE ON inbox_channels FOR EACH ROW EXECUTE FUNCTION inbox_sync_route();

CREATE OR REPLACE FUNCTION inbox_route_whatsapp(p_phone_number_id text)
RETURNS TABLE (workspace_id uuid, channel_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public AS $$
  SELECT workspace_id, channel_id FROM inbox_routes
   WHERE type = 'whatsapp' AND address = p_phone_number_id AND is_active
$$;

CREATE OR REPLACE FUNCTION inbox_route_email(p_token_hash text)
RETURNS TABLE (workspace_id uuid, channel_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public AS $$
  SELECT workspace_id, channel_id FROM inbox_routes
   WHERE type = 'email' AND token_hash = p_token_hash AND is_active
$$;

REVOKE ALL ON FUNCTION inbox_route_whatsapp(text), inbox_route_email(text), inbox_sync_route() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION inbox_route_whatsapp(text), inbox_route_email(text) TO growbiz_app;
