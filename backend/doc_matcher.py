"""Agentic Document-to-Patient & Appointment Matcher.

Automatically connects inbound documents (from WhatsApp, Email, Magic Link, or Portal)
to the right patient and appointment across all day-by-day clinic tables:
  1. follow_up_leads      (Appointments inbox & synced bookings)
  2. scheduled_calls      (Daily reminder / follow-up / no-show calls)
  3. concierge_tracks     (Daily post-surgery / appointment care tracks)
  4. waitlist_entries     (Daily waitlisted patients)
  5. calls                (Daily inbound / outbound call logs & metadata)
  6. patient_documents    (Previously verified docs with phone/email/name)
  7. Bahmni / OpenMRS EHR (UHID, phone, name & past visits)
  8. Google Calendar      (Live calendar events)
"""

from __future__ import annotations

import asyncio
import datetime as dt
import difflib
import re
from typing import Any, Dict, List, Optional

from backend.supabase_client import supabase, supabase_adapter


def normalize_phone_last10(raw: Optional[str]) -> str:
    """Extract last 10 digits for reliable phone comparison across +91/0/raw formats."""
    digits = re.sub(r"\D", "", str(raw or ""))
    if len(digits) >= 10:
        return digits[-10:]
    return digits if len(digits) >= 7 else ""


def normalize_email(raw: Optional[str]) -> str:
    """Normalize an email address for exact case-insensitive matching."""
    val = str(raw or "").strip().lower()
    m = re.search(r"[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}", val)
    return m.group(0) if m else ""


def _name_similarity(a: Optional[str], b: Optional[str]) -> float:
    """Score similarity between two patient names (handles partial/full names)."""
    sa = re.sub(r"[^a-z0-9\s]", " ", str(a or "").lower()).strip()
    sb = re.sub(r"[^a-z0-9\s]", " ", str(b or "").lower()).strip()
    sa = re.sub(r"\s+", " ", sa)
    sb = re.sub(r"\s+", " ", sb)
    if not sa or not sb or sa in ("patient", "unknown", "unknown patient") or sb in ("patient", "unknown", "unknown patient"):
        return 0.0
    if sa == sb:
        return 1.0
    ta = set(sa.split())
    tb = set(sb.split())
    if ta and tb and (ta.issubset(tb) or tb.issubset(ta)):
        return 0.90
    return difflib.SequenceMatcher(None, sa, sb).ratio()


def _parse_iso_dt(raw: Optional[str]) -> Optional[dt.datetime]:
    if not raw:
        return None
    try:
        s = str(raw).strip().replace("Z", "+00:00")
        parsed = dt.datetime.fromisoformat(s)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed
    except Exception:
        return None


def _pick_best_lead(candidates: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Prefer nearest upcoming appointment; otherwise most recent past appointment."""
    if not candidates:
        return None
    now = dt.datetime.now(dt.timezone.utc)
    upcoming = []
    past = []
    nodate = []
    for c in candidates:
        appt_dt = _parse_iso_dt(c.get("appointment_at"))
        if appt_dt is None:
            nodate.append((0.0, c))
        elif appt_dt >= now - dt.timedelta(hours=4):
            upcoming.append(((appt_dt - now).total_seconds(), c))
        else:
            past.append(((now - appt_dt).total_seconds(), c))
    if upcoming:
        upcoming.sort(key=lambda x: x[0])
        return upcoming[0][1]
    if past:
        past.sort(key=lambda x: x[0])
        return past[0][1]
    return nodate[0][1]


def _safe_select(table_name: str, cols: str, user_id: str, order_col: str = "created_at", limit: int = 200) -> List[Dict[str, Any]]:
    if not supabase:
        return []
    try:
        return (
            supabase.table(table_name)
            .select(cols)
            .eq("user_id", str(user_id))
            .order(order_col, desc=True)
            .limit(limit)
            .execute()
        ).data or []
    except Exception:
        return []


def _search_daily_patient_directory(
    *,
    user_id: str,
    p10: str,
    email: str,
    name: str,
    uhid: str,
) -> Optional[Dict[str, Any]]:
    """Search daily patient records across scheduled_calls, concierge_tracks, waitlist_entries, calls, and Bahmni EHR."""
    records: List[Dict[str, Any]] = []

    # 1. scheduled_calls (daily reminders/follow-ups)
    for r in _safe_select("scheduled_calls", "phone, trigger_at, context_json, cal_booking_uid", user_id, order_col="trigger_at"):
        ctx = r.get("context_json") or {}
        records.append({
            "source": "scheduled_calls",
            "name": ctx.get("patient_name") or ctx.get("name"),
            "phone": r.get("phone"),
            "email": normalize_email(ctx.get("email") or ctx.get("patient_email")),
            "doctor_name": ctx.get("doctor_name"),
            "calendar_event_id": r.get("cal_booking_uid") or ctx.get("calendar_event_id"),
            "date": r.get("trigger_at"),
            "uhid": ctx.get("uhid"),
        })

    # 2. concierge_tracks (day-by-day care tracks)
    for r in _safe_select("concierge_tracks", "patient_name, patient_phone, doctor_name, visit_date, followup_appointment_id", user_id, order_col="visit_date"):
        records.append({
            "source": "concierge_tracks",
            "name": r.get("patient_name"),
            "phone": r.get("patient_phone"),
            "email": "",
            "doctor_name": r.get("doctor_name"),
            "calendar_event_id": r.get("followup_appointment_id"),
            "date": r.get("visit_date"),
            "uhid": None,
        })

    # 3. waitlist_entries
    for r in _safe_select("waitlist_entries", "patient_name, phone, doctor_name, wanted_date, calendar_id", user_id, order_col="created_at"):
        records.append({
            "source": "waitlist_entries",
            "name": r.get("patient_name"),
            "phone": r.get("phone"),
            "email": "",
            "doctor_name": r.get("doctor_name"),
            "calendar_event_id": None,
            "date": r.get("wanted_date"),
            "uhid": None,
        })

    # 4. calls (daily call log metadata)
    for r in _safe_select("calls", "direction, from_number, to_number, metadata, created_at", user_id, order_col="created_at", limit=250):
        meta = r.get("metadata") or {}
        if not isinstance(meta, dict):
            meta = {}
        c_phone = r.get("from_number") if r.get("direction") == "inbound" else r.get("to_number")
        c_phone = c_phone or meta.get("phone_number") or meta.get("phone")
        c_name = meta.get("patient_name") or meta.get("customer_name") or meta.get("name")
        records.append({
            "source": "calls",
            "name": c_name,
            "phone": c_phone,
            "email": normalize_email(meta.get("email")),
            "doctor_name": meta.get("doctor_name"),
            "calendar_event_id": meta.get("calendar_event_id"),
            "date": r.get("created_at"),
            "uhid": meta.get("uhid"),
        })

    # 5. Match against collected daily records: phone -> email -> uhid -> fuzzy name
    if p10:
        for rec in records:
            if normalize_phone_last10(rec.get("phone")) == p10 and (rec.get("name") or rec.get("calendar_event_id")):
                return {**rec, "matched_via": f"{rec['source']}_phone", "confidence": 0.93}

    if email:
        for rec in records:
            if rec.get("email") and rec["email"] == email:
                return {**rec, "matched_via": f"{rec['source']}_email", "confidence": 0.92}

    if uhid:
        u_low = uhid.strip().lower()
        for rec in records:
            if rec.get("uhid") and str(rec["uhid"]).strip().lower() == u_low:
                return {**rec, "matched_via": f"{rec['source']}_uhid", "confidence": 0.95}

    if name:
        best_rec = None
        best_score = 0.0
        for rec in records:
            score = _name_similarity(name, rec.get("name"))
            if score >= 0.78 and score > best_score:
                best_score = score
                best_rec = rec
        if best_rec:
            return {**best_rec, "matched_via": f"{best_rec['source']}_name", "confidence": round(best_score, 2)}

    # 6. Bahmni / OpenMRS EHR patient lookup (UHID / phone / name)
    try:
        from backend.bahmni_openmrs_client import bahmni_client
        for q in [uhid, p10, name]:
            if not q:
                continue
            pat = bahmni_client.lookup_patient(q)
            if pat:
                return {
                    "source": "bahmni_ehr",
                    "name": pat.get("name"),
                    "phone": pat.get("phone"),
                    "email": "",
                    "doctor_name": pat.get("last_doctor"),
                    "calendar_event_id": None,
                    "date": pat.get("last_date"),
                    "uhid": pat.get("identifier"),
                    "matched_via": "bahmni_ehr",
                    "confidence": 0.90,
                }
    except Exception:
        pass

    return None


async def match_document_to_appointment(
    *,
    user_id: str,
    patient_name: Optional[str] = None,
    patient_phone: Optional[str] = None,
    patient_email: Optional[str] = None,
    doctor_name: Optional[str] = None,
    document_date: Optional[str] = None,
    patient_uhid: Optional[str] = None,
    existing_calendar_event_id: Optional[str] = None,
    existing_lead_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Agentically resolve the best matching patient & appointment across all daily clinic DBs."""
    p10 = normalize_phone_last10(patient_phone)
    email = normalize_email(patient_email)
    name = (patient_name or "").strip()
    uhid = (patient_uhid or "").strip()

    leads = _safe_select(
        "follow_up_leads",
        "id, patient_name, phone, appointment_at, source_uid, source, status, context_json",
        user_id,
        order_col="appointment_at",
        limit=250,
    )

    # 1. Explicit manual link by lead_id or calendar_event_id
    if existing_lead_id or existing_calendar_event_id:
        for l in leads:
            ctx = l.get("context_json") or {}
            cal_uid = l.get("source_uid") or ctx.get("calendar_event_id") or ctx.get("booking_id")
            if (existing_lead_id and str(l.get("id")) == str(existing_lead_id)) or (
                existing_calendar_event_id and cal_uid and str(cal_uid) == str(existing_calendar_event_id)
            ):
                return _build_match_result(l, matched_via="manual", confidence=1.0, extra_email=email)

    # 2. Direct phone match in follow_up_leads (appointments)
    if p10:
        phone_hits = [l for l in leads if normalize_phone_last10(l.get("phone")) == p10]
        best = _pick_best_lead(phone_hits)
        if best:
            return _build_match_result(best, matched_via="phone", confidence=0.97, extra_email=email)

    # 3. Email match against appointment context_json or prior documents
    if email:
        email_hits = []
        for l in leads:
            ctx = l.get("context_json") or {}
            ctx_emails = [
                normalize_email(ctx.get("email")),
                normalize_email(ctx.get("patient_email")),
                normalize_email(ctx.get("attendee_email")),
            ]
            if email in ctx_emails:
                email_hits.append(l)
        best = _pick_best_lead(email_hits)
        if best:
            return _build_match_result(best, matched_via="email", confidence=0.94, extra_email=email)

        for pd in _safe_select("patient_documents", "patient_name, patient_phone, calendar_event_id, extracted_json", user_id, limit=100):
            ex = pd.get("extracted_json") or {}
            pd_email = normalize_email(ex.get("patient_email") or (ex.get("agentic_match") or {}).get("sender_email"))
            if pd_email == email:
                learned_p10 = normalize_phone_last10(pd.get("patient_phone"))
                if learned_p10:
                    hits = [l for l in leads if normalize_phone_last10(l.get("phone")) == learned_p10]
                    best = _pick_best_lead(hits)
                    if best:
                        return _build_match_result(best, matched_via="email_history", confidence=0.9, extra_email=email)

    # 4. Name similarity match in follow_up_leads
    if name:
        scored = []
        for l in leads:
            score = _name_similarity(name, l.get("patient_name"))
            if score >= 0.78:
                scored.append((score, l))
        if scored:
            scored.sort(key=lambda x: x[0], reverse=True)
            top_score = scored[0][0]
            top_leads = [l for s, l in scored if s >= top_score - 0.05]
            best = _pick_best_lead(top_leads)
            if best:
                return _build_match_result(best, matched_via="name", confidence=round(top_score, 2), extra_email=email)

    # 5. Daily patient DB lookup across scheduled_calls, concierge_tracks, waitlist_entries, calls & Bahmni EHR
    daily_hit = await asyncio.to_thread(
        _search_daily_patient_directory,
        user_id=user_id,
        p10=p10,
        email=email,
        name=name,
        uhid=uhid,
    )
    if daily_hit:
        learned_p10 = normalize_phone_last10(daily_hit.get("phone"))
        if learned_p10:
            hits = [l for l in leads if normalize_phone_last10(l.get("phone")) == learned_p10]
            best = _pick_best_lead(hits)
            if best:
                return _build_match_result(
                    best,
                    matched_via=daily_hit["matched_via"],
                    confidence=daily_hit["confidence"],
                    extra_email=email or daily_hit.get("email", ""),
                )
        return {
            "matched": True,
            "lead_id": None,
            "calendar_event_id": daily_hit.get("calendar_event_id"),
            "calendar_id": "primary",
            "patient_name": daily_hit.get("name") or name or None,
            "patient_phone": daily_hit.get("phone") or patient_phone or None,
            "patient_email": email or daily_hit.get("email") or None,
            "doctor_name": daily_hit.get("doctor_name") or doctor_name,
            "uhid": daily_hit.get("uhid") or uhid or None,
            "appointment_at": daily_hit.get("date"),
            "matched_via": daily_hit["matched_via"],
            "confidence": daily_hit["confidence"],
        }

    # 6. Best-effort Google Calendar scan (if booked directly on Calendar and not synced to leads yet)
    if p10 or email or name:
        try:
            tokens = supabase_adapter.get_google_tokens(str(user_id))
            if tokens:
                from automation_engine import get_google_access_token
                from google_calendar_integration import gcal_client

                access_token = await get_google_access_token(tokens)
                now = dt.datetime.now(dt.timezone.utc)
                t_min = (now - dt.timedelta(days=14)).isoformat()
                t_max = (now + dt.timedelta(days=30)).isoformat()
                events = await gcal_client.list_events(access_token, t_min, t_max, calendar_id="primary")
                for ev in (events or []):
                    summary = ev.get("summary") or ""
                    desc = ev.get("description") or ""
                    priv = ((ev.get("extendedProperties") or {}).get("private") or {})
                    ev_phone = normalize_phone_last10(priv.get("caller_phone") or desc)
                    ev_attendees = " ".join(a.get("email", "") for a in (ev.get("attendees") or []))
                    ev_name = priv.get("customer_name") or summary.replace("Appointment -", "").strip()
                    matched_via = None
                    conf = 0.0
                    if p10 and ev_phone == p10:
                        matched_via, conf = "calendar_phone", 0.93
                    elif email and email in ev_attendees.lower():
                        matched_via, conf = "calendar_email", 0.92
                    elif name and _name_similarity(name, ev_name) >= 0.84:
                        matched_via, conf = "calendar_name", 0.84
                    if matched_via:
                        start_iso = (ev.get("start") or {}).get("dateTime") or (ev.get("start") or {}).get("date")
                        return {
                            "matched": True,
                            "lead_id": None,
                            "calendar_event_id": ev.get("id"),
                            "calendar_id": "primary",
                            "patient_name": ev_name or name or None,
                            "patient_phone": priv.get("caller_phone") or patient_phone,
                            "patient_email": email or None,
                            "doctor_name": priv.get("doctor_name") or doctor_name,
                            "appointment_at": start_iso,
                            "matched_via": matched_via,
                            "confidence": conf,
                        }
        except Exception as cal_exc:
            print(f"[DOC-MATCHER] Calendar fallback warning: {cal_exc}")

    return {
        "matched": False,
        "lead_id": existing_lead_id,
        "calendar_event_id": existing_calendar_event_id,
        "calendar_id": "primary",
        "patient_name": name or None,
        "patient_phone": patient_phone or None,
        "patient_email": email or None,
        "doctor_name": doctor_name or None,
        "appointment_at": None,
        "matched_via": None,
        "confidence": 0.0,
    }


def _build_match_result(
    lead: Dict[str, Any],
    *,
    matched_via: str,
    confidence: float,
    extra_email: str = "",
) -> Dict[str, Any]:
    ctx = lead.get("context_json") or {}
    cal_id = ctx.get("calendar_id") or "primary"
    cal_ev_id = lead.get("source_uid") or ctx.get("calendar_event_id") or ctx.get("booking_id")
    return {
        "matched": True,
        "lead_id": str(lead.get("id")),
        "calendar_event_id": str(cal_ev_id) if cal_ev_id else None,
        "calendar_id": cal_id,
        "patient_name": lead.get("patient_name"),
        "patient_phone": lead.get("phone"),
        "patient_email": extra_email or normalize_email(ctx.get("email") or ctx.get("patient_email")) or None,
        "doctor_name": ctx.get("doctor_name"),
        "uhid": ctx.get("uhid"),
        "appointment_at": lead.get("appointment_at"),
        "matched_via": matched_via,
        "confidence": confidence,
    }


def attach_doc_summary_to_lead(
    *,
    lead_id: Optional[str],
    doc_id: str,
    doc_type: str,
    clinical_brief: Optional[str],
    critical_flag: bool,
    validation_status: str,
    sender_email: Optional[str] = None,
) -> bool:
    """Persist attached document metadata onto the matched follow_up_leads.context_json."""
    if not supabase or not lead_id:
        return False
    try:
        res = (
            supabase.table("follow_up_leads")
            .select("context_json")
            .eq("id", str(lead_id))
            .single()
            .execute()
        )
        ctx = dict((res.data or {}).get("context_json") or {})
        attached = [d for d in (ctx.get("attached_docs") or []) if d.get("id") != doc_id]
        attached.insert(
            0,
            {
                "id": doc_id,
                "doc_type": doc_type,
                "clinical_brief": (clinical_brief or "")[:180],
                "critical_flag": bool(critical_flag),
                "validation_status": validation_status,
                "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            },
        )
        ctx["attached_docs"] = attached[:20]
        if sender_email and not ctx.get("email"):
            ctx["email"] = sender_email
        supabase.table("follow_up_leads").update({"context_json": ctx}).eq("id", str(lead_id)).execute()
        return True
    except Exception as exc:
        print(f"[DOC-MATCHER] Failed attaching doc summary to lead {lead_id}: {exc}")
        return False
