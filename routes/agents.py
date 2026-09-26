from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, BackgroundTasks
from pydantic import BaseModel
from dependencies import get_current_user
from backend.supabase_client import supabase_adapter, supabase

agents_router = APIRouter(prefix="/api/agents", tags=["agents"])

class CreateAgentRequest(BaseModel):
    name: str
    agent_type: str  # 'inbound', 'outbound', 'both'

class UpdateAgentRequest(BaseModel):
    name: str | None = None
    agent_type: str | None = None
    system_prompt: str | None = None
    voice_id: str | None = None
    enable_calendar: bool | None = None
    supported_languages: list | None = None
    enabled: bool | None = None
    metadata: dict | None = None
    dtmf_enabled: bool | None = None
    dtmf_greeting: str | None = None
    greeting_text: str | None = None
    transfer_enabled: bool | None = None
    transfer_number: str | None = None
    webhook_url: str | None = None
    lookup_sheet_id: str | None = None
    lookup_search_column: str | None = None
    lookup_instruction: str | None = None

@agents_router.get("")
async def list_agents(user: dict = Depends(get_current_user)):
    agents = supabase_adapter.get_agents(user.id)
    if agents:
        # Batch fetch all phone mappings in one query
        agent_ids = [a["id"] for a in agents]
        try:
            res = supabase.table("agent_phone_mappings").select("agent_id").in_("agent_id", agent_ids).execute()
            counts = {}
            for row in (res.data or []):
                counts[row["agent_id"]] = counts.get(row["agent_id"], 0) + 1
            for a in agents:
                a["phone_count"] = counts.get(a["id"], 0)
        except Exception:
            for a in agents:
                a["phone_count"] = 0
    return {"agents": agents}

@agents_router.post("")
async def create_agent(req: CreateAgentRequest, user: dict = Depends(get_current_user)):
    if req.agent_type not in ("inbound", "outbound", "both"):
        raise HTTPException(status_code=400, detail="agent_type must be 'inbound', 'outbound', or 'both'")
    agent = supabase_adapter.create_agent(user.id, {"name": req.name, "agent_type": req.agent_type})
    if not agent:
        raise HTTPException(status_code=500, detail="Failed to create agent")
    return agent

@agents_router.get("/{agent_id}")
async def get_agent(agent_id: str, user: dict = Depends(get_current_user)):
    agent = supabase_adapter.get_agent_by_id(agent_id, user.id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    # Surface lookup_search_column from metadata
    meta = agent.get("metadata") or {}
    agent["lookup_search_column"] = meta.get("lookup_search_column", "")
    return agent

@agents_router.put("/{agent_id}")
async def update_agent(agent_id: str, req: UpdateAgentRequest, background_tasks: BackgroundTasks, user: dict = Depends(get_current_user)):
    data = {k: v for k, v in req.model_dump().items() if v is not None}
    if not data:
        raise HTTPException(status_code=400, detail="No fields to update")
    # Store lookup_search_column in metadata (no dedicated DB column)
    if "lookup_search_column" in data:
        existing = supabase_adapter.get_agent_by_id(agent_id, user.id)
        meta = (existing or {}).get("metadata") or {}
        # Merge with metadata from request
        if "metadata" in data and isinstance(data["metadata"], dict):
            meta.update(data["metadata"])
        meta["lookup_search_column"] = data.pop("lookup_search_column")
        data["metadata"] = meta
    
    print(f"[AGENT UPDATE] {agent_id}: {data}")
    agent = supabase_adapter.update_agent(agent_id, user.id, data)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found or update failed")
        
    # Agent will handle unavailability natively in scan_day_availability.
    # Syncing to Cal.com schedule overrides requires computing the inverse of availability,
    # so we'll skip it to avoid accidentally blocking the rest of the day.
    
    return agent

@agents_router.delete("/{agent_id}")
async def delete_agent(agent_id: str, user: dict = Depends(get_current_user)):
    ok = supabase_adapter.delete_agent(agent_id, user.id)
    if not ok:
        raise HTTPException(status_code=404, detail="Agent not found or delete failed")
    return {"status": "deleted"}

# ══════════════════════════════════════════════════════════════════
# DOCTOR MANAGEMENT (ORIENTATION FLOW)
# ══════════════════════════════════════════════════════════════════

class CreateDoctorRequest(BaseModel):
    name: str
    is_walk_in: bool = False
    aliases: list[str] = []
    calendar_id: str | None = None

@agents_router.get("/{agent_id}/doctors")
async def list_doctors(agent_id: str, user: dict = Depends(get_current_user)):
    # Verify agent ownership
    agent = supabase_adapter.get_agent_by_id(agent_id, user.id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    doctors = supabase_adapter.get_doctors_for_agent(agent_id)
    return {"doctors": doctors}

@agents_router.post("/{agent_id}/doctors")
async def create_doctor(agent_id: str, req: CreateDoctorRequest, user: dict = Depends(get_current_user)):
    # Verify agent ownership
    agent = supabase_adapter.get_agent_by_id(agent_id, user.id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    
    # 1. Fetch Google Token (check agent first, fallback to user profile)
    refresh_token = agent.get("google_refresh_token")
    if not refresh_token:
        user_tokens = supabase_adapter.get_google_tokens(user.id)
        if user_tokens and user_tokens.get("refresh_token"):
            refresh_token = user_tokens.get("refresh_token")
            
    if not refresh_token and not req.is_walk_in:
        raise HTTPException(status_code=400, detail="Google Account not connected")
    
    calendar_id = req.calendar_id
    if req.is_walk_in:
        calendar_id = "walk_in"
    elif not calendar_id or calendar_id == "__auto__":
        # Refresh to access token
        try:
            from google.oauth2.credentials import Credentials
            from google.auth.transport.requests import Request
            from auth_config import CLIENT_ID, CLIENT_SECRET, TOKEN_URI
            
            creds = Credentials(
                token=None,
                refresh_token=refresh_token,
                token_uri=TOKEN_URI,
                client_id=CLIENT_ID,
                client_secret=CLIENT_SECRET,
                scopes=["https://www.googleapis.com/auth/calendar"]
            )
            creds.refresh(Request())
            access_token = creds.token
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to get Google access token: {e}")

        # Create Google Calendar
        from google_calendar_integration import gcal_client
        calendar_name = f"{req.name} - Zyphra Appointments"
        calendar_id = await gcal_client.create_calendar(access_token, calendar_name)
        if not calendar_id:
            raise HTTPException(status_code=500, detail="Failed to create Google Calendar")

    # 3. Save to Supabase
    doctor = supabase_adapter.add_doctor(
        agent_id=agent_id,
        name=req.name,
        calendar_id=calendar_id or "primary",
        is_walk_in=req.is_walk_in,
        aliases=req.aliases
    )
    if not doctor:
        raise HTTPException(status_code=500, detail="Failed to save doctor to database")
    
    return doctor

@agents_router.delete("/{agent_id}/doctors/{doctor_id}")
async def delete_doctor(agent_id: str, doctor_id: str, user: dict = Depends(get_current_user)):
    # Verify agent ownership
    agent = supabase_adapter.get_agent_by_id(agent_id, user.id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    
    # Fetch Doctor
    doctor = supabase_adapter.get_doctor_by_id(doctor_id)
    if not doctor or doctor.get("agent_id") != agent_id:
        raise HTTPException(status_code=404, detail="Doctor not found")
    
    # Fetch Google Token (check agent first, fallback to user profile)
    refresh_token = agent.get("google_refresh_token")
    if not refresh_token:
        user_tokens = supabase_adapter.get_google_tokens(user.id)
        if user_tokens and user_tokens.get("refresh_token"):
            refresh_token = user_tokens.get("refresh_token")
            
    if refresh_token:
        try:
            from google.oauth2.credentials import Credentials
            from google.auth.transport.requests import Request
            from auth_config import CLIENT_ID, CLIENT_SECRET, TOKEN_URI
            
            creds = Credentials(
                token=None,
                refresh_token=refresh_token,
                token_uri=TOKEN_URI,
                client_id=CLIENT_ID,
                client_secret=CLIENT_SECRET,
                scopes=["https://www.googleapis.com/auth/calendar"]
            )
            creds.refresh(Request())
            access_token = creds.token
            
            # Delete Google Calendar
            from google_calendar_integration import gcal_client
            await gcal_client.delete_calendar(access_token, doctor["calendar_id"])
        except Exception as e:
            print(f"[WARN] Failed to delete calendar {doctor['calendar_id']}: {e}")
            # We continue deletion in DB even if Google deletion fails (token might be expired)

    # Delete from Supabase
    ok = supabase_adapter.delete_doctor(doctor_id)
    if not ok:
        raise HTTPException(status_code=500, detail="Failed to delete doctor from database")
    
    return {"status": "deleted"}
# Phone number mappings
class PhoneMappingRequest(BaseModel):
    phone_number: str
    is_default: bool = False

@agents_router.get("/{agent_id}/phones")
async def get_agent_phones(agent_id: str, user: dict = Depends(get_current_user)):
    agent = supabase_adapter.get_agent_by_id(agent_id, user.id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    mappings = supabase_adapter.get_agent_phone_mappings(agent_id)
    return {"phones": mappings}

@agents_router.post("/{agent_id}/phones")
async def assign_phone(agent_id: str, req: PhoneMappingRequest, user: dict = Depends(get_current_user)):
    agent = supabase_adapter.get_agent_by_id(agent_id, user.id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    mapping = supabase_adapter.set_agent_phone_mapping(agent_id, req.phone_number, req.is_default)
    if not mapping:
        raise HTTPException(status_code=500, detail="Failed to assign phone number")
    return mapping

@agents_router.delete("/{agent_id}/phones/{mapping_id}")
async def unassign_phone(agent_id: str, mapping_id: str, user: dict = Depends(get_current_user)):
    agent = supabase_adapter.get_agent_by_id(agent_id, user.id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    ok = supabase_adapter.delete_agent_phone_mapping(mapping_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Phone mapping not found")
    return {"status": "deleted"}

# Analytics
@agents_router.get("/analytics/summary")
async def analytics_summary(user: dict = Depends(get_current_user)):
    if not supabase: return {"total_calls": 0, "total_duration": 0, "avg_duration": 0, "success_rate": 0}
    try:
        res = supabase.table("calls").select("id,duration,status,direction,created_at,agent_id").eq("user_id", user.id).execute()
        calls = res.data or []
        total = len(calls)
        total_dur = sum(c.get("duration") or 0 for c in calls)
        completed = sum(1 for c in calls if c.get("status") == "completed")
        return {
            "total_calls": total,
            "total_duration": total_dur,
            "avg_duration": round(total_dur / total, 1) if total else 0,
            "success_rate": round((completed / total) * 100, 1) if total else 0,
            "inbound_count": sum(1 for c in calls if c.get("direction") == "inbound"),
            "outbound_count": sum(1 for c in calls if c.get("direction") == "outbound"),
            "calls": calls,
        }
    except Exception as e:
        print(f"[Analytics] Error: {e}")
        return {"total_calls": 0, "total_duration": 0, "avg_duration": 0, "success_rate": 0}

# Knowledge Base
@agents_router.get("/{agent_id}/knowledge")
async def get_knowledge(agent_id: str, user: dict = Depends(get_current_user)):
    if not supabase: return {"documents": []}
    try:
        res = supabase.table("knowledge_documents").select("*").eq("agent_id", agent_id).eq("user_id", user.id).order("created_at", desc=True).execute()
        return {"documents": res.data or []}
    except Exception as e:
        return {"documents": []}

@agents_router.post("/{agent_id}/knowledge")
async def upload_knowledge(agent_id: str, file: UploadFile = File(...), user: dict = Depends(get_current_user)):
    agent = supabase_adapter.get_agent_by_id(agent_id, user.id)
    if not agent:
        raise HTTPException(404, "Agent not found")
    try:
        content = await file.read()
        text_content = content.decode("utf-8", errors="ignore")
        res = supabase.table("knowledge_documents").insert({
            "agent_id": agent_id,
            "user_id": user.id,
            "file_name": file.filename,
            "file_type": file.content_type or "text/plain",
            "content": text_content[:50000],
        }).execute()
        if res.data:
            return res.data[0]
        raise HTTPException(500, "Failed to save document")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, str(e))

@agents_router.delete("/{agent_id}/knowledge/{doc_id}")
async def delete_knowledge(agent_id: str, doc_id: str, user: dict = Depends(get_current_user)):
    try:
        supabase.table("knowledge_documents").delete().eq("id", doc_id).eq("user_id", user.id).execute()
        return {"status": "deleted"}
    except Exception as e:
        raise HTTPException(500, str(e))

# ══════════════════════════════════════════════════════════════════
# AIRTABLE INTEGRATION
# ══════════════════════════════════════════════════════════════════

class AirtableConfigRequest(BaseModel):
    api_key: str
    base_id: str | None = None
    orders_table: str = "Orders"
    call_logs_table: str = "Call Logs"
    flags_table: str = "Flags"

@agents_router.get("/{agent_id}/airtable")
async def get_airtable_config(agent_id: str, user: dict = Depends(get_current_user)):
    agent = supabase_adapter.get_agent_by_id(agent_id, user.id)
    if not agent:
        raise HTTPException(404, "Agent not found")
    meta = agent.get("metadata") or {}
    airtable_cfg = meta.get("airtable_config") or {}
    
    # List bases if api_key is available
    from backend.airtable_client import AirtableClient
    api_key = airtable_cfg.get("api_key") or os.environ.get("AIRTABLE_API_KEY", "")
    bases = []
    if api_key:
        client = AirtableClient(api_key=api_key)
        bases = client.list_bases()

    return {
        "config": airtable_cfg,
        "bases": bases
    }

@agents_router.post("/{agent_id}/airtable")
async def save_airtable_config(agent_id: str, req: AirtableConfigRequest, user: dict = Depends(get_current_user)):
    agent = supabase_adapter.get_agent_by_id(agent_id, user.id)
    if not agent:
        raise HTTPException(404, "Agent not found")
    
    meta = agent.get("metadata") or {}
    meta["airtable_config"] = {
        "api_key": req.api_key.strip(),
        "base_id": (req.base_id or "").strip(),
        "orders_table": req.orders_table.strip() or "Orders",
        "call_logs_table": req.call_logs_table.strip() or "Call Logs",
        "flags_table": req.flags_table.strip() or "Flags"
    }

    if supabase:
        supabase.table("agents").update({"metadata": meta}).eq("id", agent_id).execute()

    return {"status": "success", "config": meta["airtable_config"]}

@agents_router.post("/{agent_id}/airtable/test")
async def test_airtable_connection(agent_id: str, req: AirtableConfigRequest, user: dict = Depends(get_current_user)):
    from backend.airtable_client import AirtableClient
    client = AirtableClient(api_key=req.api_key.strip())
    bases = client.list_bases()
    
    table_schema = []
    if req.base_id:
        table_schema = client.get_base_schema(req.base_id.strip())

    return {
        "status": "connected",
        "bases_count": len(bases),
        "bases": bases,
        "tables": [t.get("name") for t in table_schema] if table_schema else []
    }

