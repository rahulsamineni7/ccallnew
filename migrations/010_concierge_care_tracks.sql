-- 010_concierge_care_tracks.sql
-- Concierge Desk: Post-Surgery and Appointment 2-Step Care Calls (Day 3 & Day 6)

CREATE TABLE IF NOT EXISTS concierge_tracks (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL,
    patient_name VARCHAR(100) NOT NULL,
    patient_phone VARCHAR(30) NOT NULL,
    doctor_name VARCHAR(100) NOT NULL DEFAULT 'Dr. Srinivas Kishore',
    care_type VARCHAR(50) NOT NULL DEFAULT 'post_surgery', -- 'post_surgery' | 'appointment'
    visit_date DATE NOT NULL,
    
    -- Step 1: Day 3 Call
    day3_scheduled_at TIMESTAMPTZ,
    day3_call_id UUID,
    day3_status VARCHAR(30) DEFAULT 'scheduled', -- 'scheduled' | 'dialing' | 'completed' | 'failed' | 'cancelled'
    day3_health VARCHAR(50) DEFAULT 'pending',   -- 'pending' | 'good' | 'bad' | 'followup_booked'
    day3_notes TEXT,
    day3_transcript TEXT,
    
    -- Step 2: Day 6 Call
    day6_scheduled_at TIMESTAMPTZ,
    day6_call_id UUID,
    day6_status VARCHAR(30) DEFAULT 'scheduled', -- 'scheduled' | 'dialing' | 'completed' | 'failed' | 'cancelled'
    day6_health VARCHAR(50) DEFAULT 'pending',   -- 'pending' | 'good' | 'bad' | 'followup_booked'
    day6_notes TEXT,
    day6_transcript TEXT,
    
    -- Overall Track Status
    overall_status VARCHAR(30) DEFAULT 'active', -- 'active' | 'completed' | 'needs_attention' | 'cancelled'
    followup_appointment_id VARCHAR(100),
    notes TEXT,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_concierge_tracks_user ON concierge_tracks(user_id);
CREATE INDEX IF NOT EXISTS idx_concierge_tracks_phone ON concierge_tracks(patient_phone);
CREATE INDEX IF NOT EXISTS idx_concierge_tracks_status ON concierge_tracks(overall_status);
