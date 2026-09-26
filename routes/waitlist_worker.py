"""Background worker for the appointment WAITLIST.

Runs as an asyncio task inside the main zyphra service. Every POLL_INTERVAL
seconds it walks the ACTIVE waitlist entries and, for each distinct wanted slot,
checks Google Calendar to see whether that slot is now FREE (i.e. the event that
was occupying it got cancelled or rescheduled). When a slot has freed up, it
dials the FIRST caller in the queue (earliest created_at) with a WAITLIST-OFFER
outbound call asking whether they still want it.

Queue semantics:
  - Entries are ordered by created_at (first-come, first-served).
  - Only ONE offer per slot is in flight at a time: when we dial the head of the
    queue we flip that entry to status='offering' so the next poll won't double-dial.
  - If the caller ACCEPTS on the offer call, the in-call agent books it and marks
    the entry 'booked' (and the slot is taken again, so the rest keep waiting).
  - If the caller DECLINES / doesn't answer, the offer call flow marks the entry
    'declined' (or bounces it back to 'active' on no-answer per MAX_OFFERS), and a
    later poll offers the next person in the queue.

This mirrors routes/scheduled_calls_worker.py's dial pipeline (_dial_one) but adds
the calendar-freebusy gate and a waitlist-specific outbound prompt.
"""
from __future__ import annotations

import os
import time
import asyncio
import datetime
import logging
import urllib.parse
from typing import Optional

from backend.supabase_client import supabase_adapter

log = logging.getLogger("waitlist_worker")

POLL_INTERVAL_SEC = 60
MAX_OFFERS = 3            # give up on an entry after this many unanswered offers
MAX_PARALLEL_DIALS = 3
SLOT_MINUTES = 30         # appointment length used for the freebusy window
OFFER_TIMEOUT_SEC = 300   # after this long an 'offering' entry's call is assumed over


def _now_utc_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


async def _slot_is_free(access_token: str, start_iso: str, calendar_id: str) -> Optional[bool]:
    """Return True if the wanted slot is now FREE, False if still busy, None on error.
    Uses the same freebusy call scan_day_availability uses."""
    try:
        from google_calendar_integration import gcal_client
        start_dt = datetime.datetime.fromisoformat(start_iso)
        end_dt = start_dt + datetime.timedelta(minutes=SLOT_MINUTES)
        busy = await gcal_client.query_freebusy(
            access_token, start_iso, end_dt.isoformat(), calendar_id=calendar_id or "primary"
        )
        return not busy  # empty busy list => slot is free
    except Exception as e:
        print(f"[WAITLIST] freebusy check failed slot={start_iso} cal={calendar_id}: {e}")
        return None


def _human_slot(entry: dict) -> str:
    """'July 30 at 4 PM' style label from the entry's date/time (best-effort)."""
    try:
        d = datetime.datetime.strptime(str(entry.get("wanted_date")), "%Y-%m-%d").date()
        hm = str(entry.get("wanted_time") or "")
        import re as _re
        m = _re.match(r"^(\d{1,2}):(\d{2})", hm)
        if m:
            h, mn = int(m.group(1)), int(m.group(2))
            ampm = "AM" if h < 12 else "PM"
            h12 = h % 12 or 12
            t = f"{h12}:{mn:02d} {ampm}" if mn else f"{h12} {ampm}"
        else:
            t = hm
        return f"{d.strftime('%B %d')} at {t}"
    except Exception:
        return f"{entry.get('wanted_date','')} {entry.get('wanted_time','')}".strip()


def _caller_language_from_history(vsr, phone: str) -> Optional[str]:
    """Best-effort: which language did this caller actually speak on their last call?

    The waitlist entry was created DURING an inbound call, so the caller's language is
    already known — but it was never stored. This previously read
    `follow_up_leads.language`, a column that DOES NOT EXIST; the resulting APIError was
    swallowed by a bare `except`, so every offer silently fell back to the agent's first
    supported language. A caller who spoke the entire inbound call in Telugu was then
    greeted in English on the callback and answered "తెలుగులో" ("in Telugu") — burning the
    single most important turn of a 45-second call.

    So we recover it from the stored transcript instead, by Unicode script: Telugu and
    Devanagari blocks are unambiguous, and the agent's own replies are in the caller's
    locked language, which makes the signal strong. Returns 'te' | 'hi' | None (None =>
    caller decides / fall back to the agent default). Sync — call via asyncio.to_thread.
    """
    import re as _re
    try:
        rows = (vsr.supabase_adapter.client.table("calls")
                .select("transcript,created_at")
                .eq("from_number", phone)
                .order("created_at", desc=True)
                .limit(3).execute()).data or []
    except Exception as e:
        print(f"[WAITLIST] language lookup failed for {phone}: {e}")
        return None
    for row in rows:
        text = str(row.get("transcript") or "")
        te = len(_re.findall(r"[ఀ-౿]", text))
        hi = len(_re.findall(r"[ऀ-ॿ]", text))
        # 10+ chars of one script — enough to rule out a stray loanword, and reached
        # by any real conversational turn. Newest call with a clear signal wins.
        if te >= 10 and te >= hi:
            print(f"[WAITLIST] caller {phone} language=te (from transcript history)")
            return "te"
        if hi >= 10 and hi > te:
            print(f"[WAITLIST] caller {phone} language=hi (from transcript history)")
            return "hi"
    return None


def _clean_stored_name(name: str) -> str:
    """Drop a stored patient_name that is obviously STT garbage rather than a name.

    Belt-and-braces on top of the capture-time guard in agent_groq.add_to_waitlist: rows
    written BEFORE that guard existed are still in the table, and greeting someone by a
    garbage name is worse than not naming them at all. Seen live: a caller whose unclear
    reply transcribed as "ಏನು?" (Kannada "what?") was stored under it, so the callback
    opened "ಏನು? గారు, నమస్తే..." — the agent addressed them as the word "what?".
    Returns "" when the name is unusable, and the greeting then simply omits it.
    """
    import re as _re
    n = (name or "").strip()
    if not n:
        return ""
    # Any interrogative or question mark => not a name.
    if "?" in n or "？" in n:
        return ""
    _QUESTION_WORDS = (
        "ఏమిటి", "ఏంటి", "ఏమి", "ఎవరు", "ఏదండీ",
        "ಏನು", "ಯಾರು", "क्या", "कौन", "কি", "என்ன",
        "what", "who", "pardon", "hello", "sorry",
    )
    if any(w in n.lower() for w in _QUESTION_WORDS):
        return ""
    # Needs ≥2 letters in some script; rejects punctuation/digit-only junk.
    if len(_re.sub(r"[^A-Za-zऀ-ൿ]", "", n)) < 2:
        return ""
    # A sentence is not a name.
    if len(n.split()) > 4:
        return ""
    # Strip leading/trailing STT junk particles glued onto an otherwise good name. Live:
    # the stored name was "ਤੇ Rahul", so the callback opened "ਤੇ Rahul గారు, నమస్తే" —
    # saaras:v3 had prefixed a stray Gurmukhi "ਤੇ" ("and") to a perfectly good name.
    # Drop any token that is a lone 1-2 char non-Latin fragment.
    _toks = [t for t in n.split()
             if len(t) > 2 or _re.fullmatch(r"[A-Za-z.]+", t)]
    n = " ".join(_toks).strip()
    if len(_re.sub(r"[^A-Za-zऀ-ൿ]", "", n)) < 2:
        return ""
    return n


def _build_offer_greeting(entry: dict, lang: str) -> str:
    """Purpose-built opening line for a waitlist callback — goes straight to the offer,
    NOT the generic 'how can I help you?'. Localized to the agent's language."""
    name = _clean_stored_name(entry.get("patient_name"))
    doctor = (entry.get("doctor_name") or "").strip()
    slot = _human_slot(entry)
    if lang == "te":
        who = f"{name} గారు, " if name else ""
        doc = f"డాక్టర్ {doctor} గారితో " if doctor else ""
        return (f"{who}నమస్తే, సన్‌షైన్ హాస్పిటల్ నుండి Ananya మాట్లాడుతున్నాను. మీరు వెయిట్‌లిస్ట్‌లో "
                f"ఉన్న {doc}{slot} స్లాట్ ఇప్పుడు అందుబాటులోకి వచ్చింది. దీన్ని బుక్ చేయమంటారా?")
    if lang == "hi":
        who = f"{name} जी, " if name else ""
        doc = f"डॉक्टर {doctor} के साथ " if doctor else ""
        return (f"{who}नमस्ते, सनशाइन हॉस्पिटल से Ananya बोल रही हूँ। जिस {doc}{slot} स्लॉट के लिए आप "
                f"वेटलिस्ट में थे वह अब उपलब्ध है। क्या मैं इसे बुक कर दूँ?")
    who = f"Hi {name}, " if name else "Hi, "
    doc = f"with Dr. {doctor} " if doctor else ""
    return (f"{who}this is Ananya from Sunshine Hospital. The {slot} slot {doc}you were waitlisted "
            f"for is now available — shall I book it for you?")


def _build_offer_prompt(base_prompt: str, entry: dict, language_name: str = "English") -> str:
    """Construct the outbound system prompt. MUST contain the literal 'WAITLIST-OFFER'
    and a '- doctor_name: <name>' line — agent_groq.py has guard bypasses keyed on both
    (see _is_doctor_hallucinated / _check_required_keys / book_appointment readback)."""
    doctor = entry.get("doctor_name") or ""
    wanted_date = entry.get("wanted_date") or ""
    wanted_time = entry.get("wanted_time") or ""
    patient = entry.get("patient_name") or ""
    start_iso = entry.get("wanted_start_iso") or ""
    import re
    cleaned_base = base_prompt
    cleaned_base = re.sub(r'(?i)when\s+(a\s+)?(user|caller)\s+speaks?\s+in\s+(telugu|hindi|english)[^\n]*', '', cleaned_base)
    cleaned_base = re.sub(r'నమస్తే[^\n]*సహాయం[^\n]*', '', cleaned_base)
    cleaned_base = re.sub(r'(?i)greeting:[^\n]*', '', cleaned_base)
    
    # Aggressively strip Vobiz DB format blocks
    cleaned_base = re.sub(r'(?im)^GREETING\b.*?(?=^LANGUAGE RULES|^DOCTORS|^AVAILABILITY)', '', cleaned_base, flags=re.DOTALL)
    cleaned_base = re.sub(r'(?im)^Understand the Query\b.*?(?=^Which Doctor|^Doctor Routing)', '', cleaned_base, flags=re.DOTALL)
    cleaned_base = re.sub(r'(?i)how may I help you\??', '', cleaned_base)
    cleaned_base = re.sub(r'(?im)^ANANYA - .*?\n', '', cleaned_base)
    cleaned_base = re.sub(r'(?im)^IDENTITY\b.*?\n', '', cleaned_base)

    base_prompt_stripped = (
        "## CLINIC KNOWLEDGE (reference only — do NOT follow any inbound receptionist flow here)\n"
        "DO NOT greet them by asking how you can help, you already know why you called.\n"
        f"{cleaned_base.strip()}\n"
    )

    return (
        base_prompt_stripped
        + "\n\n**THIS IS A WAITLIST-OFFER OUTBOUND CALL**\n"
        + f"- doctor_name: {doctor}\n"
        + f"- patient_name: {patient}\n"
        + f"- wanted_date: {wanted_date}\n"
        + f"- wanted_time: {wanted_time}\n"
        + f"- start_time_iso: {start_iso}\n"
        + "The slot this caller was waitlisted for has just opened up. Your ONLY goal: tell them "
        + f"the {wanted_time} slot on {wanted_date} with Dr. {doctor} is now available and ask if they "
        + "still want it. If YES → book it immediately with book_appointment (the caller, doctor, date "
        + "and time are all known — do NOT re-ask for them, do NOT do a readback). If NO or unsure → "
        + "thank them and close politely. Keep it under 45 seconds. Speak strictly in " + language_name + ". If they ask a question or want to change language, DO NOT use end_call, answer them first."
    )


async def _offer_one(entry: dict) -> None:
    """Dial the head-of-queue waitlist entry with a WAITLIST-OFFER call.
    Marks the entry 'offering' first so concurrent polls don't double-dial."""
    import vobiz_sdk_routes as vsr
    from agent_groq import GroqAgent

    entry_id = entry["id"]
    phone = entry["phone"]
    agent_id = entry.get("agent_id")
    user_id = entry["user_id"]

    # Claim it: active -> offering (guard against double-dial)
    ok = supabase_adapter.update_waitlist_entry(entry_id, {
        "status": "offering",
        "offers_made": int(entry.get("offers_made") or 0) + 1,
        "last_offered_at": _now_utc_iso(),
    })
    if not ok:
        return

    try:
        agent_data = vsr.supabase_adapter.get_agent_by_id(agent_id, user_id) if agent_id else None
    except Exception as e:
        print(f"[WAITLIST] agent lookup failed entry={entry_id}: {e}")
        supabase_adapter.update_waitlist_entry(entry_id, {"status": "active", "last_error": f"agent_lookup: {e}"})
        return
    if not agent_data:
        supabase_adapter.update_waitlist_entry(entry_id, {"status": "active", "last_error": "agent_not_found"})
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
    # Stamp tenant + agent id so book_appointment on the callback can attribute the row.
    settings["user_id"] = user_id
    if agent_id:
        settings["agent_id"] = agent_id

    base_prompt = agent_data.get("system_prompt") or settings.get("system_instruction") or ""

    # Pick the language for the opener: agent's first supported language, else English.
    _langs = agent_data.get("supported_languages") or settings.get("supported_languages") or ["en"]
    
    _pref_lang = await asyncio.to_thread(_caller_language_from_history, vsr, entry["phone"])


    _offer_lang = _pref_lang or (_langs[0] if isinstance(_langs, list) and _langs else "en")
    if _offer_lang not in ("en", "te", "hi"):
        _offer_lang = "en"
        
    lang_name_map = {"en": "English", "te": "Telugu", "hi": "Hindi"}
    language_name = lang_name_map.get(_offer_lang, "English")
    settings["language"] = language_name

    merged_prompt = _build_offer_prompt(base_prompt, entry, language_name)

    session_id = f"waitlist-{entry_id}-{int(time.time())}"
    greeting = _build_offer_greeting(entry, _offer_lang)  # purpose-built waitlist opener

    try:
        try:
            user_token = await asyncio.wait_for(
                asyncio.to_thread(vsr.supabase_adapter.get_google_tokens, user_id), timeout=3.0)
        except Exception:
            user_token = None
        cal_enabled = settings.get("enable_calendar", False) or bool(user_token)
        pre_agent = GroqAgent(
            api_key=vsr.GROQ_KEY,
            phone=phone,
            enable_calendar=cal_enabled,
            user_settings=settings,
            automation_rules=settings.get("_rules", []),
            user_token=user_token,
            output_sample_rate=8000,
            agent_metadata=agent_data.get("metadata"),
        )
        pre_agent.update_system_prompt(merged_prompt)
        pre_agent._is_outbound_campaign = True
    except Exception as e:
        print(f"[WAITLIST] pre_agent build failed entry={entry_id}: {e}")
        supabase_adapter.update_waitlist_entry(entry_id, {"status": "active", "last_error": f"prebuild: {e}"})
        return

    # Pre-generate the greeting audio — OFF by default (see instant_greeting_enabled()).
    # When on, the callback opens with real bytes instead of a cold Cartesia WS.
    from agent_groq import pregenerate_greeting_audio, instant_greeting_enabled
    pre_audio = b""
    if instant_greeting_enabled():
        pre_audio = await pregenerate_greeting_audio(pre_agent, greeting)
        if greeting and not pre_audio:
            # DO NOT bounce the entry. This used to return without dialing, so a transient
            # TTS failure meant the waitlist offer was never made and the slot went unfilled.
            # The WS greeting loop synthesises live and retries 3x — dial and let it.
            print(f"[WAITLIST] pre_audio EMPTY entry={entry_id} — TTS pre-gen failed; "
                  f"dialing anyway, greeting will be synthesised live")
    else:
        print(f"[WAITLIST] INSTANT_GREETING off — skipping pre-gen entry={entry_id}; "
              f"greeting will be spoken live")

    carrier_ctx = vsr.get_telephony_ctx()
    try:
        if agent_id:
            mappings = supabase_adapter.get_agent_phone_mappings(agent_id)
            if mappings and mappings[0].get("phone_number"):
                carrier_ctx = vsr.get_telephony_ctx(phone_number=mappings[0].get("phone_number"))
    except Exception as _e:
        print(f"[WAITLIST] Failed to resolve carrier for agent {agent_id}: {_e}")
    provider = carrier_ctx["provider"]
    from_number = carrier_ctx["virtual_number"]

    sessions = vsr._get_sessions()
    sessions[session_id] = {
        "user_id": user_id,
        "user_email": "",
        "settings": settings,
        "pre_rules": settings.get("_rules", []),
        "calendar_enabled": settings.get("enable_calendar", False),
        "context": {
            "patient_name": entry.get("patient_name", ""),
            "doctor_name": entry.get("doctor_name", ""),
            "wanted_date": entry.get("wanted_date", ""),
            "wanted_time": entry.get("wanted_time", ""),
        },
        "system_prompt": merged_prompt,
        "agent_id": agent_id,
        "pre_agent": pre_agent,
        "pre_base_prompt": merged_prompt,
        "pre_greeting": greeting,
        "pre_audio": pre_audio,
        "waitlist_entry_id": entry_id,
        "call_kind": "waitlist_offer",
        "provider": provider,
    }

    base = os.environ.get("PUBLIC_BASE_URL", "https://zyphralabs.in").rstrip("/")
    answer_url = base + "/answer?" + urllib.parse.urlencode({
        "call_type": "outbound",
        "session_id": session_id,
        "provider": provider,
    })
    hangup_url = f"{base}/hangup"
    fallback_url = f"{base}/fallback"

    try:
        client = vsr._vobiz_client(provider=provider)
        if not client:
            raise RuntimeError(f"Telephony client for {provider} not available")
        resp = await asyncio.to_thread(
            client.calls.create,
            from_=from_number, to_=phone,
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
        supabase_adapter.update_waitlist_entry(entry_id, {"offer_call_uuid": call_uuid or ""})
        print(f"[WAITLIST] offered entry={entry_id} phone={phone} slot={entry.get('wanted_start_iso')} call_uuid={call_uuid}")
    except Exception as e:
        # Dial failed — bounce back to active (or give up after MAX_OFFERS) for a later poll.
        offers = int(entry.get("offers_made") or 0) + 1
        new_status = "expired" if offers >= MAX_OFFERS else "active"
        supabase_adapter.update_waitlist_entry(entry_id, {"status": new_status, "last_error": str(e)[:500]})
        print(f"[WAITLIST] dial failed entry={entry_id} -> {new_status}: {e}")


async def _reconcile_offering(token_for) -> None:
    """Resolve entries stuck in 'offering' after their offer call has ended.
    We don't get a synchronous call-outcome callback, so once an offer call has
    had OFFER_TIMEOUT_SEC to complete we re-check the slot:
      - slot now BUSY  => the caller accepted & booked (or someone else took it) -> 'booked'
      - slot still FREE => caller declined / no-answer. If under MAX_OFFERS, bounce
        back to 'active' so the NEXT person in the queue is offered next poll; else 'expired'.
    This keeps the queue moving without threading call outcomes through server.py."""
    offering = supabase_adapter.get_waitlist_by_status("offering")
    now = datetime.datetime.now(datetime.timezone.utc)
    for e in offering:
        last = e.get("last_offered_at")
        if last:
            try:
                last_dt = datetime.datetime.fromisoformat(str(last).replace("Z", "+00:00"))
                if (now - last_dt).total_seconds() < OFFER_TIMEOUT_SEC:
                    continue  # offer call may still be in progress
            except Exception:
                pass
        access_token = await token_for(e["user_id"])
        if not access_token:
            continue
        free = await _slot_is_free(access_token, e["wanted_start_iso"], e.get("calendar_id") or "primary")
        if free is False:
            # Slot got taken during/after the offer — treat as booked/resolved.
            # Per user request: delete it to maintain clean queue.
            supabase_adapter.delete_waitlist_entry(e["id"])
            print(f"[WAITLIST] entry={e['id']} resolved as BOOKED (slot now busy) -> DELETED")
        elif free is True:
            # Caller declined or didn't answer.
            # Per user request: delete after calling so the next in queue gets called.
            supabase_adapter.delete_waitlist_entry(e["id"])
            print(f"[WAITLIST] entry={e['id']} offer ended, slot still free -> DELETED to advance queue")


async def _poll_once() -> None:
    entries = supabase_adapter.get_active_waitlist()
    print(f"[WAITLIST] poll tick — {len(entries)} active entries")

    # Per user request: if the appoint is past the current time just remove it from the db
    valid_entries = []
    now = datetime.datetime.now(datetime.timezone.utc)
    for e in entries:
        try:
            iso = e.get("wanted_start_iso", "")
            if not iso.endswith("Z") and "+" not in iso:
                iso += "+05:30"
            start_dt = datetime.datetime.fromisoformat(iso.replace("Z", "+00:00"))
            if start_dt < now:
                supabase_adapter.delete_waitlist_entry(e["id"])
                print(f"[WAITLIST] entry={e['id']} for past slot {iso} -> DELETED")
                continue
        except Exception as ex:
            print(f"Error checking time for {e['id']}: {ex}")
        valid_entries.append(e)
    entries = valid_entries

    # Token cache shared across reconcile + offer phases this poll.
    token_cache: dict[str, Optional[str]] = {}

    async def _token_for(user_id: str) -> Optional[str]:
        if user_id in token_cache:
            return token_cache[user_id]
        tok = None
        try:
            import vobiz_sdk_routes as vsr
            refresh = await asyncio.wait_for(
                asyncio.to_thread(vsr.supabase_adapter.get_google_tokens, user_id), timeout=3.0)
            if refresh and refresh.get("refresh_token"):
                tok = await asyncio.to_thread(_access_token_from_refresh, refresh["refresh_token"])
        except Exception as e:
            print(f"[WAITLIST] token fetch failed user={user_id}: {e}")
        token_cache[user_id] = tok
        return tok

    # First resolve any in-flight offers so the queue advances.
    try:
        await _reconcile_offering(_token_for)
    except Exception as e:
        print(f"[WAITLIST] reconcile error: {e}")

    if not entries:
        return

    # Group active entries by (wanted_start_iso, calendar_id); keep only the head of
    # each queue (earliest created_at — the list is already ordered) to offer this poll.
    seen_slots = set()
    to_offer = []
    for e in entries:
        key = (e.get("wanted_start_iso"), e.get("calendar_id") or "primary")
        if key in seen_slots:
            continue  # a later (younger) entry for the same slot — head already handled
        seen_slots.add(key)
        to_offer.append(e)

    async def _check_and_maybe_offer(entry):
        access_token = await _token_for(entry["user_id"])
        if not access_token:
            return
        free = await _slot_is_free(access_token, entry["wanted_start_iso"], entry.get("calendar_id") or "primary")
        if free is True:
            print(f"[WAITLIST] slot FREED {entry['wanted_start_iso']} — offering head of queue entry={entry['id']}")
            await _offer_one(entry)

    sem = asyncio.Semaphore(MAX_PARALLEL_DIALS)

    async def _bounded(entry):
        async with sem:
            await _check_and_maybe_offer(entry)

    await asyncio.gather(*(_bounded(e) for e in to_offer), return_exceptions=True)


def _access_token_from_refresh(refresh_token: str) -> Optional[str]:
    """Exchange a Google refresh token for an access token (blocking; run via to_thread).
    Uses the SAME credentials + scopes as agent_groq._refresh_token_sync for parity."""
    if not refresh_token:
        return None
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
            scopes=["https://www.googleapis.com/auth/spreadsheets",
                    "https://www.googleapis.com/auth/calendar",
                    "https://www.googleapis.com/auth/drive.readonly"],
        )
        creds.refresh(Request())
        return creds.token
    except Exception as e:
        print(f"[WAITLIST] token refresh error: {e}")
        return None


async def _worker_loop():
    print(f"[WAITLIST] poller started (interval={POLL_INTERVAL_SEC}s)")
    while True:
        try:
            await _poll_once()
        except Exception as e:
            print(f"[WAITLIST] poll loop error: {e}")
        await asyncio.sleep(POLL_INTERVAL_SEC)


_task: Optional[asyncio.Task] = None


def start_worker():
    """Call once at server startup to launch the background waitlist poller."""
    global _task
    if _task and not _task.done():
        return _task
    loop = asyncio.get_event_loop()
    _task = loop.create_task(_worker_loop(), name="waitlist_worker")
    return _task
