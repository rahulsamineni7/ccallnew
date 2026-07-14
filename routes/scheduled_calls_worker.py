"""Background worker that dials due scheduled_calls rows.

Runs as an asyncio task inside the main zyphra service. Every POLL_INTERVAL
seconds it claims pending rows where trigger_at <= now() and dials them via
the existing Vobiz outbound machinery.

Flow per row:
  1. UPDATE status=pending → dialing (claim)
  2. Render template.greeting and template.instructions with row.context_json
  3. Build the same session_id pattern used by make_vobiz_outbound
  4. Pre-build GroqAgent with merged prompt (system_prompt + instructions)
  5. Vobiz client.calls.create → answer_url points at /answer
  6. UPDATE status → dialed (or failed on exception)
"""
from __future__ import annotations

import os
import re
import time
import asyncio
import datetime
import logging
import urllib.parse
from typing import Optional

from backend.supabase_client import supabase as sb

log = logging.getLogger("scheduled_calls_worker")

POLL_INTERVAL_SEC = 60
MAX_RETRIES = 3
MAX_PARALLEL_DIALS = 5  # don't overwhelm Vobiz


def _now_utc_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _bump_campaign(campaign_id, kind: str) -> None:
    """Increment dialed/failed counter and mark campaign 'completed' when all done."""
    if not campaign_id:
        return
    try:
        c = sb.table("scheduled_call_campaigns").select("total,dialed,failed").eq("id", campaign_id).single().execute()
        if not c.data:
            return
        total = c.data["total"] or 0
        dialed = (c.data["dialed"] or 0) + (1 if kind == "dialed" else 0)
        failed = (c.data["failed"] or 0) + (1 if kind == "failed" else 0)
        payload = {"dialed": dialed, "failed": failed}
        if dialed + failed >= total:
            payload["status"] = "completed"
        sb.table("scheduled_call_campaigns").update(payload).eq("id", campaign_id).execute()
    except Exception as e:
        log.warning(f"[WORKER] _bump_campaign({campaign_id}, {kind}) failed: {e}")


def _claim_due_rows(limit: int = 20) -> list[dict]:
    """Fetch pending rows whose trigger_at has passed, mark them 'dialing' atomically.
    Honors sequential campaign mode: rows where the prior position is still
    pending/dialing are skipped this poll.
    Returns the claimed rows."""
    now = _now_utc_iso()
    r = sb.table("scheduled_calls").select("*") \
        .eq("status", "pending") \
        .lte("trigger_at", now) \
        .order("trigger_at") \
        .limit(limit).execute()
    rows = r.data or []
    if not rows:
        return []

    # Cache campaign lookups for this poll
    camp_cache: dict[str, dict] = {}

    def _campaign(cid):
        if cid not in camp_cache:
            cr = sb.table("scheduled_call_campaigns").select("*").eq("id", cid).single().execute()
            camp_cache[cid] = cr.data or {}
        return camp_cache[cid]

    claimed = []
    for row in rows:
        cid = row.get("campaign_id")
        if cid:
            camp = _campaign(cid)
            if camp.get("mode") == "sequential":
                pos = row.get("sequence_position") or 0
                if pos > 1:
                    # Check the immediately-prior position — must be dialed/failed/cancelled
                    prev = sb.table("scheduled_calls").select("status") \
                        .eq("campaign_id", cid).eq("sequence_position", pos - 1) \
                        .limit(1).execute()
                    prev_row = (prev.data or [None])[0]
                    if prev_row and prev_row["status"] not in ("dialed", "failed", "cancelled"):
                        # Previous still in flight — wait for next poll
                        continue
        upd = sb.table("scheduled_calls").update({"status": "dialing"}) \
            .eq("id", row["id"]).eq("status", "pending").execute()
        if upd.data:
            claimed.append(upd.data[0])
            # Mark campaign as running on first claim
            if cid:
                camp = _campaign(cid)
                if camp.get("status") == "pending":
                    sb.table("scheduled_call_campaigns").update({"status": "running"}).eq("id", cid).execute()
                    camp["status"] = "running"
    return claimed


def _render(text: str, ctx: dict) -> str:
    """Replace {key} placeholders with values from ctx (case-insensitive)."""
    if not text or not ctx:
        return text or ""
    out = text
    for k, v in (ctx or {}).items():
        out = re.sub(r"\{" + re.escape(k) + r"\}", str(v), out, flags=re.IGNORECASE)
        out = re.sub(r"\{\{\s*" + re.escape(k) + r"\s*\}\}", str(v), out, flags=re.IGNORECASE)
    # Strip any unresolved placeholders
    out = re.sub(r"\{\{[^}]*\}\}", "", out)
    out = re.sub(r"\{[^}]*\}", "", out)
    return out.strip()


async def _dial_one(row: dict) -> None:
    """Dispatch one scheduled call via the existing Vobiz outbound pipeline."""
    import vobiz_sdk_routes as vsr  # late import — module also reads env at import time
    from agent_groq import GroqAgent

    row_id = row["id"]
    phone = row["phone"]
    agent_id = row["agent_id"]
    user_id = row["user_id"]
    kind = row["kind"]
    ctx = row.get("context_json") or {}

    # Per-row overrides (from campaigns / manual schedules) take precedence.
    # If both override fields are present, we skip the template entirely.
    override_greeting = ctx.get("_override_greeting")
    override_instr = ctx.get("_override_instructions")

    tpl = None
    if not override_greeting:
        # Need to fall back to a template
        tpl_id = row.get("template_id")
        if tpl_id:
            t = sb.table("scheduled_call_templates").select("*").eq("id", tpl_id).single().execute()
            tpl = t.data
        if not tpl:
            t = sb.table("scheduled_call_templates").select("*") \
                .eq("agent_id", agent_id).eq("kind", kind).limit(1).execute()
            tpl = (t.data or [None])[0]
        if not tpl:
            log.error(f"[WORKER] no template for row {row_id} (kind={kind}) — failing")
            sb.table("scheduled_calls").update({"status": "failed", "last_error": "no_template"}) \
                .eq("id", row_id).execute()
            _bump_campaign(row.get("campaign_id"), "failed")
            return

    raw_greeting = override_greeting or (tpl["greeting"] if tpl else "")
    raw_instr = override_instr or (tpl["instructions"] if tpl else "")
    greeting = _render(raw_greeting, ctx)
    instructions = _render(raw_instr, ctx)

    # Load agent config + user settings
    try:
        agent_data = vsr.supabase_adapter.get_agent_by_id(agent_id, user_id)
    except Exception as e:
        log.error(f"[WORKER] agent lookup failed row={row_id}: {e}")
        sb.table("scheduled_calls").update({"status": "failed", "last_error": f"agent_lookup: {e}"}) \
            .eq("id", row_id).execute()
        return
    if not agent_data:
        sb.table("scheduled_calls").update({"status": "failed", "last_error": "agent_not_found"}) \
            .eq("id", row_id).execute()
        return

    settings = vsr._resolve_user_settings(user_id)
    if agent_data.get("voice_id"):
        settings["voice_id"] = agent_data["voice_id"]
    if agent_data.get("enable_calendar") is not None:
        settings["enable_calendar"] = agent_data["enable_calendar"]
    if agent_data.get("supported_languages"):
        settings["supported_languages"] = agent_data["supported_languages"]
    if agent_data.get("transfer_number"):
        settings["transfer_number"] = agent_data["transfer_number"]

    base_prompt = agent_data.get("system_prompt") or settings.get("system_instruction") or ""
    merged_prompt = base_prompt
    if instructions:
        merged_prompt += "\n\n**THIS IS A SCHEDULED OUTBOUND CALL** (kind=" + kind + ")\n" + instructions
    # Inject context summary so the agent has full picture
    if ctx:
        merged_prompt += "\n\nCaller information (use naturally, never mention how you know this):\n"
        for k, v in ctx.items():
            if v:
                merged_prompt += f"- {k}: {v}\n"

    # Build session for /answer
    session_id = f"sched-{row_id}-{int(time.time())}"

    try:
        try:
            user_token = await asyncio.wait_for(
                asyncio.to_thread(vsr.supabase_adapter.get_google_tokens, user_id),
                timeout=3.0,
            )
        except Exception:
            user_token = None

        cal_enabled = settings.get("enable_calendar", False)
        if not cal_enabled and user_token:
            cal_enabled = True
        pre_agent = GroqAgent(
            api_key=vsr.GROQ_KEY,
            phone=phone,
            enable_calendar=cal_enabled,
            user_settings=settings,
            automation_rules=settings.get("_rules", []),
            user_token=user_token,
            output_sample_rate=24000,
            agent_metadata=agent_data.get("metadata"),
        )
        pre_agent.update_system_prompt(merged_prompt)
        log.info(f"[WORKER] pre_agent built row={row_id} phone={phone}")

        # LLM pre-warm so first user turn doesn't pay cold-start cost.
        # Runs in background while Vobiz dials (~8-12s of ringing time).
        if getattr(pre_agent, "_use_groq_primary", False) or getattr(pre_agent, "_use_bedrock", False):
            current_ist = datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30)
            upcoming = [(("Today" if i==0 else "Tomorrow" if i==1 else (current_ist+datetime.timedelta(days=i)).strftime("%A")) + "=" + (current_ist+datetime.timedelta(days=i)).strftime("%A %B %d")) for i in range(7)]
            static_sys = pre_agent.OUTPUT_CONTRACT + pre_agent.system_instruction
            dyn_ctx = f"[TODAY]: {current_ist.strftime('%A %Y-%m-%d')} IST.\n[UPCOMING DAYS]: {', '.join(upcoming)}"
            warm_messages = [
                {"role": "system", "content": static_sys},
                {"role": "system", "content": dyn_ctx},
                # Telugu warm ping → primes Bedrock inference for Telugu tokens
                {"role": "user", "content": "నమస్తే"},
            ]
            async def _prewarm():
                _t = time.time()
                try:
                    await pre_agent._llm_warm(warm_messages, max_tokens=4, temperature=0.0)
                    _prov = "groq" if getattr(pre_agent, "_use_groq_primary", False) else "bedrock"
                    log.info(f"[WORKER] LLM prewarm done row={row_id} in {int((time.time()-_t)*1000)}ms provider={_prov}")
                except Exception as _e:
                    log.warning(f"[WORKER] LLM prewarm failed row={row_id}: {_e}")
            asyncio.create_task(_prewarm())
    except Exception as e:
        log.error(f"[WORKER] pre_agent build failed row={row_id}: {e}")
        sb.table("scheduled_calls").update({"status": "failed", "last_error": f"prebuild: {e}"}) \
            .eq("id", row_id).execute()
        return

    # Pre-gen greeting audio (so first turn plays instantly)
    pre_audio = b""
    if greeting:
        try:
            from cartesia import AsyncCartesia as _AC
            _cart = _AC(api_key=os.environ.get("CARTESIA_API_KEY"))
            _voice_id, _lang, _model = pre_agent._get_voice_settings(greeting)
            _native_mulaw = os.environ.get("CARTESIA_NATIVE_MULAW", "1") == "1"
            _of = ({"container": "raw", "encoding": "pcm_mulaw", "sample_rate": 8000}
                   if _native_mulaw
                   else {"container": "raw", "encoding": "pcm_s16le", "sample_rate": 24000})
            _ws = await _cart.tts.websocket()
            _out = await _ws.send(
                model_id=_model, transcript=greeting,
                voice={"mode": "id", "id": _voice_id},
                output_format=_of, language=_lang, stream=True,
            )
            chunks = []
            async for ac in _out:
                if hasattr(ac, "audio") and ac.audio:
                    chunks.append(ac.audio)
            await _ws.close()
            pre_audio = b"".join(chunks)
            log.info(f"[WORKER] pre_audio ready row={row_id} bytes={len(pre_audio)}")
        except Exception as e:
            log.warning(f"[WORKER] greeting tts failed row={row_id}: {e} (proceeding without)")

    # Stash session
    sessions = vsr._get_sessions()
    sessions[session_id] = {
        "user_id":          user_id,
        "user_email":       "",
        "settings":         settings,
        "pre_rules":        settings.get("_rules", []),
        "calendar_enabled": settings.get("enable_calendar", False),
        "context":          ctx,
        "system_prompt":    merged_prompt,
        "agent_id":         agent_id,
        "pre_agent":        pre_agent,
        "pre_base_prompt":  merged_prompt,
        "pre_greeting":     greeting,
        "pre_audio":        pre_audio,
        "scheduled_call_id": row_id,
        "call_kind":        kind,
    }

    # Build URLs
    base = os.environ.get("PUBLIC_BASE_URL", "https://zyphralabs.in").rstrip("/")
    answer_url = base + "/answer?" + urllib.parse.urlencode({
        "call_type":  "outbound",
        "session_id": session_id,
    })
    hangup_url   = f"{base}/hangup"
    fallback_url = f"{base}/fallback"

    # Dial
    try:
        client = vsr._vobiz_client()
        if not client:
            raise RuntimeError("Vobiz SDK not installed")
        resp = await asyncio.to_thread(
            client.calls.create,
            from_=vsr.VOBIZ_FROM_NUMBER, to_=phone,
            answer_url=answer_url, answer_method="POST",
            hangup_url=hangup_url, hangup_method="POST",
            fallback_url=fallback_url, fallback_method="POST",
        )
        call_uuid = (
            getattr(resp, "request_uuid", None)
            or getattr(resp, "call_uuid", None)
            or getattr(resp, "uuid", None)
            or (resp.get("request_uuid") if isinstance(resp, dict) else None)
            or (resp.get("call_uuid") if isinstance(resp, dict) else None)
            or ""
        )
        sb.table("scheduled_calls").update({
            "status": "dialed",
            "dialed_at": _now_utc_iso(),
            "call_uuid": call_uuid or "",
        }).eq("id", row_id).execute()
        log.info(f"[WORKER] dialed row={row_id} phone={phone} call_uuid={call_uuid}")
        _bump_campaign(row.get("campaign_id"), "dialed")
    except Exception as e:
        retries = int(row.get("retries") or 0) + 1
        if retries >= MAX_RETRIES:
            sb.table("scheduled_calls").update({
                "status": "failed", "retries": retries, "last_error": str(e)[:500],
            }).eq("id", row_id).execute()
            log.error(f"[WORKER] dial gave up row={row_id} after {retries} tries: {e}")
            _bump_campaign(row.get("campaign_id"), "failed")
        else:
            # Bounce back to pending for the next poll
            sb.table("scheduled_calls").update({
                "status": "pending", "retries": retries, "last_error": str(e)[:500],
            }).eq("id", row_id).execute()
            log.warning(f"[WORKER] dial failed row={row_id} retry {retries}/{MAX_RETRIES}: {e}")


async def _worker_loop():
    log.info(f"[WORKER] scheduled_calls poller started (interval={POLL_INTERVAL_SEC}s)")
    while True:
        try:
            rows = _claim_due_rows()
            if rows:
                log.info(f"[WORKER] claimed {len(rows)} due rows")
                sem = asyncio.Semaphore(MAX_PARALLEL_DIALS)

                async def _bounded(row):
                    async with sem:
                        await _dial_one(row)
                await asyncio.gather(*(_bounded(r) for r in rows), return_exceptions=True)
        except Exception as e:
            log.error(f"[WORKER] poll loop error: {e}")
        await asyncio.sleep(POLL_INTERVAL_SEC)


_task: Optional[asyncio.Task] = None


def start_worker():
    """Call once at server startup to launch the background task."""
    global _task
    if _task and not _task.done():
        return _task
    loop = asyncio.get_event_loop()
    _task = loop.create_task(_worker_loop(), name="scheduled_calls_worker")
    return _task
