-- ══════════════════════════════════════════════════════════════════════
-- SCHEMA CONSOLIDATION MIGRATION
-- ══════════════════════════════════════════════════════════════════════

-- 1. CREATE UNIFIED CALLS TABLE
CREATE TABLE IF NOT EXISTS calls (
    id SERIAL PRIMARY KEY,
    user_id UUID NOT NULL,
    agent_id UUID REFERENCES agents(id) ON DELETE SET NULL,
    direction TEXT NOT NULL DEFAULT 'inbound' CHECK (direction IN ('inbound', 'outbound')),
    call_sid TEXT,
    from_number TEXT,
    to_number TEXT,
    status TEXT DEFAULT 'in-progress',
    duration INTEGER DEFAULT 0,
    cost NUMERIC DEFAULT 0,
    transcript TEXT,
    system_prompt TEXT,
    metadata JSONB DEFAULT '{}',
    created_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_calls_user_id ON calls(user_id);
CREATE INDEX IF NOT EXISTS idx_calls_agent_id ON calls(agent_id);
CREATE INDEX IF NOT EXISTS idx_calls_direction ON calls(user_id, direction);
CREATE INDEX IF NOT EXISTS idx_calls_created ON calls(user_id, created_at DESC);

-- 2. ADD timezone TO user_profiles
ALTER TABLE user_profiles ADD COLUMN IF NOT EXISTS timezone TEXT DEFAULT 'Asia/Kolkata';

-- 3. RENAME app_workflows → workflows
ALTER TABLE IF EXISTS app_workflows RENAME TO workflows;

-- 4. DROP OLD TABLES
DROP TABLE IF EXISTS cars CASCADE;
DROP TABLE IF EXISTS wallets CASCADE;
DROP TABLE IF EXISTS usage_tracking CASCADE;
DROP TABLE IF EXISTS twilio_usage CASCADE;
DROP TABLE IF EXISTS twilio_numbers CASCADE;
DROP TABLE IF EXISTS twilio_accounts CASCADE;
DROP TABLE IF EXISTS tenant_numbers CASCADE;
DROP TABLE IF EXISTS app_integrations CASCADE;
DROP TABLE IF EXISTS inbound_calls CASCADE;
DROP TABLE IF EXISTS outbound_calls CASCADE;

-- 5. RLS on calls
ALTER TABLE calls ENABLE ROW LEVEL SECURITY;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE tablename = 'calls' AND policyname = 'Users can manage own calls') THEN
        CREATE POLICY "Users can manage own calls" ON calls FOR ALL
            USING (auth.uid() = user_id)
            WITH CHECK (auth.uid() = user_id);
    END IF;
END $$;
