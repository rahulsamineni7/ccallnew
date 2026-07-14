










-- Add webhook_url and voice API columns to agents table
ALTER TABLE agents ADD COLUMN IF NOT EXISTS webhook_url TEXT DEFAULT NULL;
ALTER TABLE agents ADD COLUMN IF NOT EXISTS voice_api_enabled BOOLEAN DEFAULT FALSE;
ALTER TABLE agents ADD COLUMN IF NOT EXISTS voice_api_key TEXT DEFAULT NULL;













