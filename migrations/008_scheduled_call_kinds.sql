-- ══════════════════════════════════════════════════════════════════════
-- Extend scheduled_calls / scheduled_call_templates kind enum for the new
-- per-kind outbound prompts: rating, lab_results, pre_call.
-- (feedback, reminder, no_show, custom already existed.)
-- ══════════════════════════════════════════════════════════════════════

-- NOTE: existing rows already use 'waitlist_offer' (and the original enum had
-- 'followup'/'no_show'), so the new CHECK is a strict SUPERSET — dropping any
-- previously-valid value would violate the constraint against live data.

-- NOTE: the table has MULTIPLE kind check constraints from earlier migrations
-- (both `scheduled_calls_kind_check` and the older `sc_kind_check`). ALL of them
-- must be dropped, or the strictest one keeps rejecting the new kinds. This block
-- drops EVERY check constraint whose definition references `kind`, then adds ours.

-- scheduled_calls.kind — drop all kind-related check constraints dynamically
DO $$
DECLARE r RECORD;
BEGIN
    FOR r IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'scheduled_calls'::regclass
          AND contype = 'c'
          AND pg_get_constraintdef(oid) ILIKE '%kind%'
    LOOP
        EXECUTE 'ALTER TABLE scheduled_calls DROP CONSTRAINT ' || quote_ident(r.conname);
    END LOOP;
END $$;
ALTER TABLE scheduled_calls
    ADD CONSTRAINT scheduled_calls_kind_check
    CHECK (kind IN ('reminder', 'followup', 'no_show', 'custom', 'waitlist_offer',
                    'feedback', 'rating', 'lab_results', 'pre_call'));

-- scheduled_call_templates.kind — same dynamic drop
DO $$
DECLARE r RECORD;
BEGIN
    FOR r IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'scheduled_call_templates'::regclass
          AND contype = 'c'
          AND pg_get_constraintdef(oid) ILIKE '%kind%'
    LOOP
        EXECUTE 'ALTER TABLE scheduled_call_templates DROP CONSTRAINT ' || quote_ident(r.conname);
    END LOOP;
END $$;
ALTER TABLE scheduled_call_templates
    ADD CONSTRAINT scheduled_call_templates_kind_check
    CHECK (kind IN ('reminder', 'followup', 'no_show', 'custom', 'waitlist_offer',
                    'feedback', 'rating', 'lab_results', 'pre_call'));
