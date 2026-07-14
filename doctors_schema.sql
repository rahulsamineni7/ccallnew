-- SQL Script to create the `doctors` table in Supabase
-- Please run this in your Supabase SQL Editor

CREATE TABLE IF NOT EXISTS public.doctors (
    id UUID DEFAULT gen_random_uuid() PRIMARY KEY,
    agent_id UUID NOT NULL REFERENCES public.agents(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    calendar_id TEXT NOT NULL,
    is_walk_in BOOLEAN DEFAULT false,
    aliases TEXT[] DEFAULT '{}',
    created_at TIMESTAMP WITH TIME ZONE DEFAULT timezone('utc'::text, now()) NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT timezone('utc'::text, now()) NOT NULL
);

-- Add an index for faster lookups by agent
CREATE INDEX IF NOT EXISTS doctors_agent_id_idx ON public.doctors(agent_id);

-- Add RLS policies if Row Level Security is enabled
-- (You can skip these if RLS is not strictly enforced in your environment yet)
ALTER TABLE public.doctors ENABLE ROW LEVEL SECURITY;

CREATE POLICY "Enable read access for all" ON public.doctors FOR SELECT USING (true);
CREATE POLICY "Enable all access for service role" ON public.doctors USING (true);
