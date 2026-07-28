-- ══════════════════════════════════════════════════════════════════════
-- WAITLIST — callers waiting for a busy slot to free up
-- ══════════════════════════════════════════════════════════════════════
-- When a caller wants a slot that is already booked, they can be waitlisted.
-- A background poller (routes/waitlist_worker.py) checks each active entry's
-- wanted slot on Google Calendar every ~60s. When the slot frees up (the
-- occupying event was cancelled/rescheduled), it dials the waitlisted callers
-- in QUEUE ORDER (earliest created_at first) with a WAITLIST-OFFER outbound
-- call. If a caller declines, the next in queue is offered on a later poll.

CREATE TABLE IF NOT EXISTS waitlist_entries (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id         UUID NOT NULL,                       -- tenant (agent owner)
    agent_id        UUID REFERENCES agents(id) ON DELETE CASCADE,

    -- Who to call back (phone from caller ID, name spoken by caller)
    phone           TEXT NOT NULL,
    patient_name    TEXT NOT NULL DEFAULT '',

    -- What they want
    doctor_name     TEXT NOT NULL DEFAULT '',
    calendar_id     TEXT,                                -- doctor's GCal id to watch (NULL => 'primary')
    wanted_date     DATE NOT NULL,                       -- YYYY-MM-DD IST
    wanted_time     TEXT NOT NULL,                       -- HH:MM 24h IST
    wanted_start_iso TEXT NOT NULL,                      -- 'YYYY-MM-DDTHH:MM:SS+05:30' — exact slot to re-check

    -- The event that was occupying the slot when we waitlisted them (best-effort;
    -- may be empty if we only knew the slot was busy via freebusy). The poller
    -- treats the slot as "freed" when freebusy shows it OPEN again.
    busy_event_id   TEXT,

    -- Lifecycle. 'active' = waiting; 'offering' = an outbound offer call is in
    -- flight; 'booked' = caller accepted & slot rebooked; 'declined' = caller
    -- said no (skip on future frees); 'expired'/'cancelled' = no longer valid.
    status          TEXT NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active', 'offering', 'booked', 'declined', 'expired', 'cancelled')),

    offer_call_uuid TEXT,                                -- Vobiz uuid of the in-flight offer call
    offers_made     INTEGER NOT NULL DEFAULT 0,          -- how many times we've called this entry
    last_offered_at TIMESTAMPTZ,
    last_error      TEXT,

    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),  -- QUEUE ORDER: earliest first
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Poller scans active entries by slot; queue order is created_at.
CREATE INDEX IF NOT EXISTS idx_wl_active
    ON waitlist_entries(wanted_start_iso, created_at)
    WHERE status = 'active';
CREATE INDEX IF NOT EXISTS idx_wl_user ON waitlist_entries(user_id);
CREATE INDEX IF NOT EXISTS idx_wl_status ON waitlist_entries(status);

-- ── RLS ───────────────────────────────────────────────────────────────
ALTER TABLE waitlist_entries ENABLE ROW LEVEL SECURITY;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_policies
                   WHERE tablename = 'waitlist_entries'
                   AND policyname = 'Users can manage own waitlist') THEN
        CREATE POLICY "Users can manage own waitlist" ON waitlist_entries FOR ALL
            USING (auth.uid() = user_id)
            WITH CHECK (auth.uid() = user_id);
    END IF;
END $$;
