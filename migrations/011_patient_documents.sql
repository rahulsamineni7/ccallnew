-- 011_patient_documents.sql
-- Document Intake, Sarvam Vision OCR Bounding Boxes, and Patient/Doctor Verification

CREATE TABLE IF NOT EXISTS patient_documents (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL,
    patient_name VARCHAR(150),
    patient_phone VARCHAR(40),
    doctor_name VARCHAR(120),
    source_channel VARCHAR(30) NOT NULL DEFAULT 'portal', -- 'whatsapp' | 'web' | 'email' | 'portal'
    doc_type VARCHAR(50) NOT NULL DEFAULT 'other',         -- 'prescription' | 'lab_report' | 'imaging_report' | 'discharge_summary' | 'referral' | 'consent_form' | 'id_insurance' | 'bill_invoice' | 'other'
    original_filename VARCHAR(255),
    mime_type VARCHAR(100),
    storage_key TEXT NOT NULL,
    page_count INT NOT NULL DEFAULT 1,
    page_image_keys JSONB NOT NULL DEFAULT '[]'::jsonb,    -- rendered PNG keys per page for bounding-box viewer
    sarvam_job_id VARCHAR(120),
    raw_ocr_blocks JSONB NOT NULL DEFAULT '[]'::jsonb,     -- pages -> blocks with bbox_norm, coordinates, confidence, text
    extracted_json JSONB NOT NULL DEFAULT '{}'::jsonb,     -- structured fields linked to block_ids
    clinical_brief TEXT,
    critical_flag BOOLEAN NOT NULL DEFAULT FALSE,
    confidence_score FLOAT DEFAULT 0.0,
    validation_status VARCHAR(30) NOT NULL DEFAULT 'processing', -- 'processing' | 'pending_patient' | 'pending_doctor' | 'verified' | 'failed'
    error_message TEXT,
    magic_token VARCHAR(120) UNIQUE,
    calendar_event_id VARCHAR(160),
    calendar_id VARCHAR(160),
    verified_by VARCHAR(60),
    verified_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_patient_docs_user ON patient_documents(user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_patient_docs_phone ON patient_documents(patient_phone);
CREATE INDEX IF NOT EXISTS idx_patient_docs_status ON patient_documents(validation_status);
CREATE INDEX IF NOT EXISTS idx_patient_docs_token ON patient_documents(magic_token);
CREATE INDEX IF NOT EXISTS idx_patient_docs_critical ON patient_documents(critical_flag) WHERE critical_flag = TRUE;

