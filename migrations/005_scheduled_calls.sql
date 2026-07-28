-- ══════════════════════════════════════════════════════════════════════
-- SCHEDULED CALLS — reminders & follow-ups
-- ══════════════════════════════════════════════════════════════════════
-- Two tables:
--   scheduled_call_templates: reusable prompt per (agent, kind)
--   scheduled_calls:          one row per pending/dialed outbound call

-- ── 1. TEMPLATES ─────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS scheduled_call_templates (
    id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id        UUID NOT NULL,
    agent_id       UUID NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    kind           TEXT NOT NULL CHECK (kind IN ('reminder', 'followup', 'no_show', 'custom')),
    enabled        BOOLEAN NOT NULL DEFAULT TRUE,

    -- Offset semantics
    offset_value   INTEGER,                              -- 30, 1, 2 (NULL for 'custom')
    offset_unit    TEXT CHECK (offset_unit IN ('minutes_before', 'hours_before', 'days_before', 'days_after')),

    -- Prompt parts
    greeting       TEXT NOT NULL,                        -- spoken opener; supports {placeholders}
    instructions   TEXT NOT NULL DEFAULT '',             -- appended to agent's system_prompt for this call kind

    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    UNIQUE (agent_id, kind)
);

CREATE INDEX IF NOT EXISTS idx_sct_user ON scheduled_call_templates(user_id);
CREATE INDEX IF NOT EXISTS idx_sct_agent ON scheduled_call_templates(agent_id);

-- ── 2. INSTANCES ─────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS scheduled_calls (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id         UUID NOT NULL,
    agent_id        UUID NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    template_id    UUID REFERENCES scheduled_call_templates(id) ON DELETE SET NULL,

    -- Source linkage (NULL for manual schedules)
    cal_booking_uid TEXT,

    -- Who/when to call
    phone           TEXT NOT NULL,
    trigger_at      TIMESTAMPTZ NOT NULL,
    kind            TEXT NOT NULL CHECK (kind IN ('reminder', 'followup', 'no_show', 'custom')),

    -- Rendered context — patient name, doctor, appointment time, etc.
    context_json    JSONB NOT NULL DEFAULT '{}',

    -- Lifecycle
    status          TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'dialing', 'dialed', 'cancelled', 'failed')),
    retries         INTEGER NOT NULL DEFAULT 0,
    last_error      TEXT,
    dialed_at       TIMESTAMPTZ,
    call_uuid       TEXT,                                -- Vobiz call uuid once dialed (for log lookups)

    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by      UUID                                 -- user_id for manual; NULL for auto via Cal.com webhook
);

-- Partial index: poller does `WHERE status='pending' AND trigger_at <= now()`
CREATE INDEX IF NOT EXISTS idx_sc_pending_due
    ON scheduled_calls(trigger_at)
    WHERE status = 'pending';

CREATE INDEX IF NOT EXISTS idx_sc_user ON scheduled_calls(user_id);
CREATE INDEX IF NOT EXISTS idx_sc_cal_uid ON scheduled_calls(cal_booking_uid)
    WHERE cal_booking_uid IS NOT NULL;

-- ── 3. RLS ───────────────────────────────────────────────────────────
ALTER TABLE scheduled_call_templates ENABLE ROW LEVEL SECURITY;
ALTER TABLE scheduled_calls          ENABLE ROW LEVEL SECURITY;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_policies
                   WHERE tablename = 'scheduled_call_templates'
                   AND policyname = 'Users can manage own templates') THEN
        CREATE POLICY "Users can manage own templates" ON scheduled_call_templates FOR ALL
            USING (auth.uid() = user_id)
            WITH CHECK (auth.uid() = user_id);
    END IF;

    IF NOT EXISTS (SELECT 1 FROM pg_policies
                   WHERE tablename = 'scheduled_calls'
                   AND policyname = 'Users can manage own scheduled calls') THEN
        CREATE POLICY "Users can manage own scheduled calls" ON scheduled_calls FOR ALL
            USING (auth.uid() = user_id)
            WITH CHECK (auth.uid() = user_id);
    END IF;
END $$;

-- ── 4. SEED default templates for the existing 'test' agent ───────────
-- Agent 'test' (Dr. Srinivas Kishore ENT) — 176c22ff-0a97-4f6a-9a39-e4887dfc965b
-- Tenant 655b1b48-66b6-4455-9a92-3fcac8c377eb
INSERT INTO scheduled_call_templates (user_id, agent_id, kind, offset_value, offset_unit, greeting, instructions)
VALUES
    ('655b1b48-66b6-4455-9a92-3fcac8c377eb',
     '176c22ff-0a97-4f6a-9a39-e4887dfc965b',
     'reminder',
     1, 'hours_before',
     '{patient_name} గారు, 1 గంటలో డాక్టర్ {doctor_name} గారితో మీ అపాయింట్‌మెంట్ ఉంది. రావడానికి సిద్ధంగా ఉన్నారా?',
     'This is a REMINDER call. Goal: confirm the patient is coming. If yes → close politely. If no → offer to reschedule via check_availability_of_slots. Do NOT probe for medical info. Keep the call under 60 seconds.'),

    ('655b1b48-66b6-4455-9a92-3fcac8c377eb',
     '176c22ff-0a97-4f6a-9a39-e4887dfc965b',
     'followup',
     1, 'days_after',
     '{patient_name} గారు, నిన్న డాక్టర్ {doctor_name} గారితో మీ విజిట్ ఎలా జరిగింది? ఏమైనా ప్రశ్నలు ఉన్నాయా?',
     'This is a FOLLOW-UP call (1 day after visit). Goal: ask how the visit went, capture any concerns. If patient reports complications or new symptoms → say "నేను స్టాఫ్‌కి కనెక్ట్ చేస్తాను" and call_transfer. Otherwise close warmly.'),

    ('655b1b48-66b6-4455-9a92-3fcac8c377eb',
     '176c22ff-0a97-4f6a-9a39-e4887dfc965b',
     'no_show',
     2, 'hours_before',  -- arbitrary; triggered manually by no_show webhook
     '{patient_name} గారు, ఈ రోజు {appointment_time}కి మీ అపాయింట్‌మెంట్ మిస్ అయింది. మరో రోజు బుక్ చేయాలనుకుంటున్నారా?',
     'This is a MISSED-APPOINTMENT call. Goal: offer to reschedule. If yes → use check_availability_of_slots + book_appointment normally. If no/silent → close politely.')
ON CONFLICT (agent_id, kind) DO NOTHING;
