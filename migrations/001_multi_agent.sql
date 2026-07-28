-- ══════════════════════════════════════════════════════════════════════
-- MULTI-AGENT SCHEMA MIGRATION
-- Safe: All additive. No existing tables modified destructively.
-- Revert: DROP TABLE agent_phone_mappings, agents; ALTER TABLE app_workflows DROP COLUMN agent_id; ALTER TABLE calls DROP COLUMN agent_id; ALTER TABLE outbound_calls DROP COLUMN agent_id;
-- ══════════════════════════════════════════════════════════════════════

-- 1. AGENTS TABLE — core multi-agent entity
CREATE TABLE IF NOT EXISTS agents (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL,
    name TEXT NOT NULL,
    agent_type TEXT NOT NULL DEFAULT 'inbound' CHECK (agent_type IN ('inbound', 'outbound', 'both')),
    system_prompt TEXT NOT NULL DEFAULT '',
    voice_id TEXT,
    enable_calendar BOOLEAN DEFAULT FALSE,
    supported_languages TEXT[] DEFAULT ARRAY['en', 'te', 'hi'],
    enabled BOOLEAN DEFAULT TRUE,
    metadata JSONB DEFAULT '{}'::jsonb,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
);

-- Index for fast user lookup
CREATE INDEX IF NOT EXISTS idx_agents_user_id ON agents(user_id);
CREATE INDEX IF NOT EXISTS idx_agents_enabled ON agents(user_id, enabled);

-- 2. AGENT-PHONE MAPPINGS — routes inbound numbers to specific agents
CREATE TABLE IF NOT EXISTS agent_phone_mappings (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    agent_id UUID NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    phone_number TEXT NOT NULL,
    is_default BOOLEAN DEFAULT FALSE,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
    CONSTRAINT agent_phone_unique UNIQUE(phone_number)
);

CREATE INDEX IF NOT EXISTS idx_agent_phone_number ON agent_phone_mappings(phone_number);

-- 3. ADD agent_id TO EXISTING TABLES (nullable, backward compatible)

-- Workflows can optionally belong to an agent
ALTER TABLE app_workflows ADD COLUMN IF NOT EXISTS agent_id UUID REFERENCES agents(id) ON DELETE SET NULL;

-- Call logs track which agent handled the call
ALTER TABLE calls ADD COLUMN IF NOT EXISTS agent_id UUID;
ALTER TABLE outbound_calls ADD COLUMN IF NOT EXISTS agent_id UUID;

-- 4. RLS POLICIES (if using Supabase Row Level Security)
ALTER TABLE agents ENABLE ROW LEVEL SECURITY;
ALTER TABLE agent_phone_mappings ENABLE ROW LEVEL SECURITY;

-- Users can only see their own agents
CREATE POLICY IF NOT EXISTS "Users can manage own agents"
    ON agents FOR ALL
    USING (auth.uid() = user_id)
    WITH CHECK (auth.uid() = user_id);

-- Users can manage phone mappings for their agents
CREATE POLICY IF NOT EXISTS "Users can manage own agent phone mappings"
    ON agent_phone_mappings FOR ALL
    USING (agent_id IN (SELECT id FROM agents WHERE user_id = auth.uid()))
    WITH CHECK (agent_id IN (SELECT id FROM agents WHERE user_id = auth.uid()));
