-- ══════════════════════════════════════════════════════════════════════
-- HUMAN ESCALATIONS — context handed to a human before the transfer rings
-- ══════════════════════════════════════════════════════════════════════
-- When a caller asks to speak to a human, the agent calls the `call_transfer`
-- tool. Before the transfer number is dialed, the WS handler summarizes the
-- conversation so far and writes a row here. Only AFTER this row exists does
-- the phone ring — so whoever picks up can open the Human Escalation tab and
-- already see WHY the call was transferred and WHAT happened before it.
--
-- Ordering is the whole point: ring-then-log would leave the human answering
-- blind for the first few seconds of the call, which is exactly when they need
-- the context most.

CREATE TABLE IF NOT EXISTS human_escalations (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id         UUID NOT NULL,                       -- tenant (agent owner)
    agent_id        UUID REFERENCES agents(id) ON DELETE SET NULL,

    -- Which call, and who was on it
    call_uuid       TEXT NOT NULL DEFAULT '',            -- Vobiz call uuid (A-leg)
    call_id         BIGINT,                              -- calls.id, when already logged
    caller_phone    TEXT NOT NULL DEFAULT '',
    caller_name     TEXT NOT NULL DEFAULT '',
    direction       TEXT NOT NULL DEFAULT 'inbound',
    language        TEXT NOT NULL DEFAULT '',            -- locked call language (en/te/hi)

    -- WHY we transferred + WHAT happened before it. `reason` is one short line
    -- for the list view; `summary` is the readable recap; `transcript` is the
    -- verbatim fallback for when the summary is thin or the LLM was unavailable.
    reason          TEXT NOT NULL DEFAULT '',
    summary         TEXT NOT NULL DEFAULT '',
    transcript      TEXT NOT NULL DEFAULT '',
    turn_count      INTEGER NOT NULL DEFAULT 0,

    -- Where it was sent, and whether the dial actually happened. `transfer_state`
    -- records the ordering guarantee: 'pending' = context stored, not yet dialed;
    -- 'dialed' = the transfer API accepted it; 'failed' = we could not connect and
    -- the agent stayed on the call.
    transfer_number TEXT NOT NULL DEFAULT '',
    transfer_state  TEXT NOT NULL DEFAULT 'pending'
                    CHECK (transfer_state IN ('pending', 'dialed', 'failed')),
    transfer_error  TEXT,

    -- Admin workflow
    status          TEXT NOT NULL DEFAULT 'open'
                    CHECK (status IN ('open', 'resolved')),
    resolved_at     TIMESTAMPTZ,
    resolved_by     UUID,
    notes           TEXT NOT NULL DEFAULT '',

    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),  -- newest-first in the UI
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- The tab lists a tenant's open escalations newest-first; that's the only hot query.
CREATE INDEX IF NOT EXISTS idx_human_escalations_user_created
    ON human_escalations (user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_human_escalations_open
    ON human_escalations (user_id, status, created_at DESC);
-- Looking a row up by call (e.g. to attach the final transcript at hangup).
CREATE INDEX IF NOT EXISTS idx_human_escalations_call_uuid
    ON human_escalations (call_uuid);

ALTER TABLE human_escalations ENABLE ROW LEVEL SECURITY;

-- Tenants see only their own escalations (same policy shape as waitlist_entries).
DROP POLICY IF EXISTS human_escalations_owner ON human_escalations;
CREATE POLICY human_escalations_owner ON human_escalations
    FOR ALL USING (auth.uid() = user_id) WITH CHECK (auth.uid() = user_id);

-- The server writes these rows with the service key, which bypasses RLS.
GRANT ALL ON human_escalations TO service_role;
