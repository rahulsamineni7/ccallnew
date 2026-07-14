-- ══════════════════════════════════════════════════════════════════════
-- FOLLOW-UP LEADS + CAMPAIGNS
-- ══════════════════════════════════════════════════════════════════════
-- - follow_up_leads:           inbox of patients-to-call from Cal.com etc.
-- - scheduled_call_campaigns:  groups N scheduled_calls into a batch
-- - scheduled_calls:           +campaign_id, +sequence_position columns

-- ── 1. follow_up_leads ────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS follow_up_leads (
    id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id          UUID NOT NULL,
    agent_id         UUID NOT NULL REFERENCES agents(id) ON DELETE CASCADE,

    source           TEXT NOT NULL DEFAULT 'cal.com',     -- 'cal.com' | 'manual' | 'csv'
    reason           TEXT NOT NULL,                       -- 'booking_created' | 'no_show' | 'cancellation' | 'manual'
    source_uid       TEXT,                                -- Cal.com booking uid (for dedup)

    patient_name     TEXT,
    phone            TEXT NOT NULL,
    context_json     JSONB NOT NULL DEFAULT '{}',         -- appointment_time, doctor_name, etc.

    appointment_at   TIMESTAMPTZ,                         -- when the appointment is/was (for date filtering)
    status           TEXT NOT NULL DEFAULT 'pending'
                     CHECK (status IN ('pending', 'scheduled', 'dismissed')),
    scheduled_call_id UUID,                               -- back-ref once actioned (no FK to avoid circular)

    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (source_uid)                                   -- prevent duplicate Cal.com webhooks
);

CREATE INDEX IF NOT EXISTS idx_fl_user_status ON follow_up_leads(user_id, status);
CREATE INDEX IF NOT EXISTS idx_fl_appointment_at ON follow_up_leads(appointment_at);
CREATE INDEX IF NOT EXISTS idx_fl_agent ON follow_up_leads(agent_id);


-- ── 2. scheduled_call_campaigns ───────────────────────────────────────
CREATE TABLE IF NOT EXISTS scheduled_call_campaigns (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id     UUID NOT NULL,
    agent_id    UUID NOT NULL REFERENCES agents(id) ON DELETE CASCADE,

    name        TEXT NOT NULL,
    mode        TEXT NOT NULL DEFAULT 'sequential'
                CHECK (mode IN ('sequential', 'parallel')),

    -- The prompt that was used (so we can show in campaign details)
    greeting     TEXT NOT NULL,
    instructions TEXT NOT NULL DEFAULT '',

    start_at    TIMESTAMPTZ NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'running', 'completed', 'cancelled')),
    total       INTEGER NOT NULL DEFAULT 0,
    dialed      INTEGER NOT NULL DEFAULT 0,
    failed      INTEGER NOT NULL DEFAULT 0,

    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by  UUID
);

CREATE INDEX IF NOT EXISTS idx_scc_user_status ON scheduled_call_campaigns(user_id, status);


-- ── 3. scheduled_calls — add campaign linkage ─────────────────────────
ALTER TABLE scheduled_calls
    ADD COLUMN IF NOT EXISTS campaign_id        UUID REFERENCES scheduled_call_campaigns(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS sequence_position  INTEGER;

CREATE INDEX IF NOT EXISTS idx_sc_campaign ON scheduled_calls(campaign_id, sequence_position)
    WHERE campaign_id IS NOT NULL;


-- ── 4. RLS ────────────────────────────────────────────────────────────
ALTER TABLE follow_up_leads             ENABLE ROW LEVEL SECURITY;
ALTER TABLE scheduled_call_campaigns    ENABLE ROW LEVEL SECURITY;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE tablename = 'follow_up_leads' AND policyname = 'Users can manage own leads') THEN
        CREATE POLICY "Users can manage own leads" ON follow_up_leads FOR ALL
            USING (auth.uid() = user_id) WITH CHECK (auth.uid() = user_id);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE tablename = 'scheduled_call_campaigns' AND policyname = 'Users can manage own campaigns') THEN
        CREATE POLICY "Users can manage own campaigns" ON scheduled_call_campaigns FOR ALL
            USING (auth.uid() = user_id) WITH CHECK (auth.uid() = user_id);
    END IF;
END $$;
