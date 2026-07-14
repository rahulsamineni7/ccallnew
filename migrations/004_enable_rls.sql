-- ═══════════════════════════════════════════════════════════════════
-- ROW LEVEL SECURITY (RLS) — Production hardening
-- Run this in Supabase SQL Editor
-- Your backend uses service_role key (bypasses RLS).
-- This protects against direct access via the anon/publishable key.
-- ═══════════════════════════════════════════════════════════════════

-- ── AGENTS ──────────────────────────────────────────────────────────
ALTER TABLE agents ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Users manage own agents" ON agents;
CREATE POLICY "Users manage own agents" ON agents
  FOR ALL USING (user_id = auth.uid());

-- ── CALLS ───────────────────────────────────────────────────────────
ALTER TABLE calls ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Users see own calls" ON calls;
CREATE POLICY "Users see own calls" ON calls
  FOR ALL USING (user_id = auth.uid());

-- ── USER_WALLETS ────────────────────────────────────────────────────
ALTER TABLE user_wallets ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Users see own wallet" ON user_wallets;
CREATE POLICY "Users see own wallet" ON user_wallets
  FOR SELECT USING (user_id = auth.uid());

-- No INSERT/UPDATE/DELETE for wallets via anon key (only backend can modify)
DROP POLICY IF EXISTS "Deny wallet writes" ON user_wallets;
CREATE POLICY "Deny wallet writes" ON user_wallets
  FOR INSERT WITH CHECK (false);
CREATE POLICY "Deny wallet updates" ON user_wallets
  FOR UPDATE USING (false);
CREATE POLICY "Deny wallet deletes" ON user_wallets
  FOR DELETE USING (false);

-- ── WALLET_TRANSACTIONS ─────────────────────────────────────────────
ALTER TABLE wallet_transactions ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Users see own transactions" ON wallet_transactions;
CREATE POLICY "Users see own transactions" ON wallet_transactions
  FOR SELECT USING (user_id = auth.uid());

DROP POLICY IF EXISTS "Deny transaction writes" ON wallet_transactions;
CREATE POLICY "Deny transaction writes" ON wallet_transactions
  FOR INSERT WITH CHECK (false);

-- ── AGENT_PHONE_MAPPINGS ────────────────────────────────────────────
ALTER TABLE agent_phone_mappings ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Users manage own agent phones" ON agent_phone_mappings;
CREATE POLICY "Users manage own agent phones" ON agent_phone_mappings
  FOR ALL USING (
    agent_id IN (SELECT id FROM agents WHERE user_id = auth.uid())
  );

-- ── WORKFLOWS ───────────────────────────────────────────────────────
ALTER TABLE workflows ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Users manage own workflows" ON workflows;
CREATE POLICY "Users manage own workflows" ON workflows
  FOR ALL USING (user_id = auth.uid());

-- ── LEADS ───────────────────────────────────────────────────────────
ALTER TABLE leads ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Users see own leads" ON leads;
CREATE POLICY "Users see own leads" ON leads
  FOR ALL USING (user_id = auth.uid());

-- ── APP_OPTIONS ─────────────────────────────────────────────────────
ALTER TABLE app_options ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Users manage own options" ON app_options;
CREATE POLICY "Users manage own options" ON app_options
  FOR ALL USING (user_id = auth.uid());

-- ── USER_PROFILES ───────────────────────────────────────────────────
ALTER TABLE user_profiles ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Users see own profile" ON user_profiles;
CREATE POLICY "Users see own profile" ON user_profiles
  FOR ALL USING (user_id = auth.uid());

-- ── TENANT_NUMBERS ──────────────────────────────────────────────────
ALTER TABLE tenant_numbers ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Users see own numbers" ON tenant_numbers;
CREATE POLICY "Users see own numbers" ON tenant_numbers
  FOR ALL USING (user_id = auth.uid());
