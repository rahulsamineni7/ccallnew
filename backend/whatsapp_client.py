"""WhatsApp Cloud API sender — Booking, Rescheduling & Cancellation Notifications.

Design constraints:
  * NEVER raise into the call path. A WhatsApp failure must not fail an appointment.
  * Send exactly once per event action (idempotent dedupe on event_id).
  * Times are formatted in IST.
  * Supports Meta WhatsApp Cloud API (with template & text message fallback).
"""

import os
import re
import json
import asyncio
import datetime
from collections import OrderedDict
from typing import Optional, Dict, Any

import httpx

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
GRAPH_VERSION = os.environ.get("META_WA_GRAPH_VERSION", "v20.0")

# ── Idempotency ──────────────────────────────────────────────────────────────────
_SENT = OrderedDict()
_SENT_MAX = 2000
_SENT_LOCK = asyncio.Lock()


def _already_sent(key: str) -> bool:
    if not key:
        return False
    if key in _SENT:
        return True
    _SENT[key] = True
    while len(_SENT) > _SENT_MAX:
        _SENT.popitem(last=False)
    return False


def normalize_recipient_msisdn(raw: str) -> str:
    """Return a WhatsApp-ready MSISDN (digits, country code, no '+'), or "" if implausible."""
    d = re.sub(r"\D", "", str(raw or ""))
    if not d:
        return ""
    if d.startswith("00"):
        d = d[2:]
    if len(d) == 11 and d.startswith("0"):
        d = d[1:]                       # local trunk prefix: 0XXXXXXXXXX
    if len(d) == 10 and d[0] in "6789":
        return "91" + d                 # bare Indian mobile
    if len(d) == 12 and d.startswith("91") and d[2] in "6789":
        return d                        # already +91
    if len(d) == 11 and d.startswith("1"):
        return d                        # North American +1
    if 10 <= len(d) <= 15:
        return d                        # other international number
    return ""


def format_ist(start_time: str):
    """('Friday, 07 August 2026', '02:00 PM') in IST, or (raw, '') if unparseable."""
    raw = str(start_time or "")
    try:
        s = raw.strip().replace("Z", "+00:00")
        dt = datetime.datetime.fromisoformat(s)
        dt = dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)
        return dt.strftime("%A, %d %B %Y"), dt.strftime("%I:%M %p")
    except Exception as e:
        return raw, ""


def _clean_param(v, fallback: str) -> str:
    """WhatsApp rejects a template parameter containing a newline, tab, or 4+ spaces."""
    s = re.sub(r"[\r\n\t]+", " ", str(v or "").strip())
    s = re.sub(r" {4,}", "   ", s)
    return (s[:120] or fallback)


def _get_wa_credentials():
    token = os.environ.get("META_WA_ACCESS_TOKEN")
    phone_id = os.environ.get("META_WA_PHONE_NUMBER_ID", "1015623348299673")
    if not token:
        try:
            from dotenv import load_dotenv
            load_dotenv()
            token = os.environ.get("META_WA_ACCESS_TOKEN")
        except Exception:
            pass
    return token, phone_id


async def send_whatsapp_text_message(
    *,
    to_phone: str,
    message_text: str,
    event_id: str = "",
) -> bool:
    """Send a plain WhatsApp text message via Meta Cloud API."""
    token, phone_id = _get_wa_credentials()
    if not token or not phone_id:
        print("[WA] skip: META_WA_ACCESS_TOKEN / META_WA_PHONE_NUMBER_ID not configured")
        return False

    to = normalize_recipient_msisdn(to_phone)
    if not to:
        print(f"[WA] skip: implausible recipient number {to_phone!r}")
        return False

    if event_id:
        async with _SENT_LOCK:
            if _already_sent(event_id):
                print(f"[WA] skip: message already sent for event {event_id}")
                return False

    url = f"https://graph.facebook.com/{GRAPH_VERSION}/{phone_id}/messages"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "text",
        "text": {"preview_url": False, "body": message_text}
    }

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.post(url, headers=headers, json=payload)
        if r.status_code in (200, 201):
            print(f"[WA] Text message SENT to {to}")
            return True
        print(f"[WA] Text send failed to {to}: HTTP {r.status_code} - {r.text[:300]}")
        _explain(r)
        return False
    except Exception as e:
        print(f"[WA] Text send error: {e}")
        return False


async def send_appointment_confirmation(
    *,
    patient_phone: str,
    patient_name: str,
    doctor_name: str,
    start_time: str,
    event_id: str = "",
    clinic_name: str = "Vislon Hospital",
    uhid: str = "",
    booking_id: str = "",
) -> bool:
    """Send appointment confirmation message to patient."""
    token, phone_id = _get_wa_credentials()
    if not token or not phone_id:
        return False

    to = normalize_recipient_msisdn(patient_phone)
    if not to:
        return False

    norm_st = str(start_time or "")[:16]
    dedupe_key_phone = f"book_{to}_{norm_st}"
    dedupe_key_event = f"book_ev_{event_id}" if event_id else ""
    dedupe_key_booking = f"book_bid_{booking_id}" if booking_id else ""
    async with _SENT_LOCK:
        if _already_sent(dedupe_key_phone) or (dedupe_key_event and _already_sent(dedupe_key_event)) or (dedupe_key_booking and _already_sent(dedupe_key_booking)):
            print(f"[WA] skip: confirmation already sent to {to} for {norm_st} (deduped)")
            return False

    app_date, app_time = format_ist(start_time)
    p_name_display = f"{patient_name} (UHID: {uhid})" if uhid else patient_name

    # Build clear, helpful text message
    text_msg = (
        f"🏥 *{clinic_name}*\n"
        f"✅ *Appointment Confirmed*\n\n"
        f"Dear {patient_name},\n"
        f"Your appointment has been successfully booked.\n\n"
        f"👨‍⚕️ *Doctor:* {doctor_name}\n"
        f"📅 *Date:* {app_date}\n"
        f"⏰ *Time:* {app_time}\n"
        f"{f'🆔 *UHID:* {uhid}' + chr(10) if uhid else ''}"
        f"{f'🎫 *Booking ID:* {booking_id}' + chr(10) if booking_id else ''}\n"
        f"📍 *Location:* Vislon Hospital, Hyderabad\n"
        f"📞 *Helpline:* +91 8065481676\n\n"
        f"_Please arrive 10 minutes prior to your scheduled slot._"
    )

    template = os.environ.get("META_WA_TEMPLATE_NAME", "appointment_confirmed")
    lang = os.environ.get("META_WA_TEMPLATE_LANG", "en_US")
    url = f"https://graph.facebook.com/{GRAPH_VERSION}/{phone_id}/messages"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    # Attempt template first if configured
    params = [
        _clean_param(p_name_display, "Patient"),
        _clean_param(doctor_name, "your doctor"),
        _clean_param(app_date, "the scheduled date"),
        _clean_param(app_time, "the scheduled time"),
        _clean_param("+" + to, to),
    ]
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "template",
        "template": {
            "name": template,
            "language": {"code": lang},
            "components": [{
                "type": "body",
                "parameters": [{"type": "text", "text": p} for p in params],
            }],
        },
    }

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.post(url, headers=headers, json=payload)
        if r.status_code in (200, 201):
            print(f"[WA] Confirmation template SENT to {to}")
            return True
        # If template failed, fallback to direct formatted text message
        print(f"[WA] Template failed ({r.status_code}), falling back to direct text...")
        return await send_whatsapp_text_message(to_phone=to, message_text=text_msg)
    except Exception as e:
        print(f"[WA] Error sending confirmation: {e}")
        return await send_whatsapp_text_message(to_phone=to, message_text=text_msg)


async def send_appointment_rescheduled(
    *,
    patient_phone: str,
    patient_name: str,
    doctor_name: str,
    new_start_time: str,
    old_start_time: str = "",
    event_id: str = "",
    clinic_name: str = "Vislon Hospital",
    uhid: str = "",
    booking_id: str = "",
) -> bool:
    """Send appointment rescheduling notification to patient."""
    to = normalize_recipient_msisdn(patient_phone)
    if not to:
        return False

    dedupe_key = f"resched_{event_id or booking_id or (to + '_' + new_start_time)}"
    async with _SENT_LOCK:
        if _already_sent(dedupe_key):
            return False

    new_date, new_time = format_ist(new_start_time)
    text_msg = (
        f"🏥 *{clinic_name}*\n"
        f"🔄 *Appointment Rescheduled*\n\n"
        f"Dear {patient_name},\n"
        f"Your appointment has been successfully rescheduled to a new time.\n\n"
        f"👨‍⚕️ *Doctor:* {doctor_name}\n"
        f"📅 *New Date:* {new_date}\n"
        f"⏰ *New Time:* {new_time}\n"
        f"{f'🆔 *UHID:* {uhid}' + chr(10) if uhid else ''}\n"
        f"📍 *Location:* Vislon Hospital, Hyderabad\n"
        f"📞 *Helpline:* +91 8065481676"
    )

    return await send_whatsapp_text_message(to_phone=to, message_text=text_msg)


async def send_appointment_cancelled(
    *,
    patient_phone: str,
    patient_name: str,
    doctor_name: str,
    start_time: str = "",
    event_id: str = "",
    reason: str = "Patient request",
    clinic_name: str = "Vislon Hospital",
    uhid: str = "",
) -> bool:
    """Send appointment cancellation notification to patient."""
    to = normalize_recipient_msisdn(patient_phone)
    if not to:
        return False

    dedupe_key = f"cancel_{event_id or (to + '_' + start_time)}"
    async with _SENT_LOCK:
        if _already_sent(dedupe_key):
            return False

    app_date, app_time = format_ist(start_time) if start_time else ("scheduled date", "")
    text_msg = (
        f"🏥 *{clinic_name}*\n"
        f"❌ *Appointment Cancelled*\n\n"
        f"Dear {patient_name},\n"
        f"Your appointment with *{doctor_name}*{f' on {app_date} at {app_time}' if app_time else ''} has been cancelled.\n\n"
        f"To book a new appointment at any time, please call us at *+91 8065481676*."
    )

    return await send_whatsapp_text_message(to_phone=to, message_text=text_msg)


async def send_payment_confirmation(
    *,
    patient_phone: str,
    patient_name: str,
    amount: Any,
    payment_id: str,
    service_name: str = "OPD Consultation",
    doctor_name: str = "",
    uhid: str = "",
    clinic_name: str = "Vislon Hospital",
) -> bool:
    """Send payment receipt confirmation to patient via WhatsApp."""
    to = normalize_recipient_msisdn(patient_phone)
    if not to:
        return False

    dedupe_key = f"pay_{payment_id}"
    async with _SENT_LOCK:
        if _already_sent(dedupe_key):
            return False

    try:
        formatted_amount = f"₹{float(amount):,.2f}"
    except (ValueError, TypeError):
        formatted_amount = str(amount)

    current_date = datetime.datetime.now(IST).strftime("%d %B %Y, %I:%M %p")

    text_msg = (
        f"🏥 *{clinic_name}*\n"
        f"💳 *Payment Receipt Confirmed*\n\n"
        f"Dear {patient_name},\n"
        f"We have received your payment of *{formatted_amount}* successfully.\n\n"
        f"🧾 *Transaction ID:* {payment_id}\n"
        f"📋 *Service:* {service_name}\n"
        f"{f'👨‍⚕️ *Doctor:* {doctor_name}' + chr(10) if doctor_name else ''}"
        f"{f'🆔 *UHID:* {uhid}' + chr(10) if uhid else ''}"
        f"📅 *Timestamp:* {current_date}\n\n"
        f"📍 *Location:* Vislon Hospital, Hyderabad\n"
        f"📞 *Helpline:* +91 8065481676\n\n"
        f"_Thank you for choosing Vislon Hospital._"
    )

    tpl_ok = await send_whatsapp_template_message(
        to_phone=to,
        template_name="payment_receipt_v1",
        language_code="en_US",
        body_params=[
            patient_name or "Valued Patient",
            formatted_amount,
            service_name,
            payment_id,
            current_date,
        ]
    )
    if tpl_ok:
        return True

    return await send_whatsapp_text_message(to_phone=to, message_text=text_msg)


async def send_payment_link(
    *,
    patient_phone: str,
    patient_name: str,
    amount: Any,
    payment_url: str,
    doctor_name: str = "",
    service_name: str = "OPD Consultation",
    clinic_name: str = "Vislon Hospital",
) -> bool:
    """Send pre-consultation Razorpay payment link to patient via WhatsApp."""
    to = normalize_recipient_msisdn(patient_phone)
    if not to:
        return False

    try:
        formatted_amount = f"₹{float(amount):,.2f}"
    except (ValueError, TypeError):
        formatted_amount = str(amount)

    text_msg = (
        f"🏥 *{clinic_name}*\n"
        f"💳 *Consultation Fee Payment Link*\n\n"
        f"Dear {patient_name},\n"
        f"To confirm your {service_name}{f' with *{doctor_name}*' if doctor_name else ''}, please complete the payment of *{formatted_amount}* using the secure link below:\n\n"
        f"🔗 *Pay Online:* {payment_url}\n\n"
        f"Once the payment is completed, your appointment token will be automatically activated.\n"
        f"📞 *Helpline:* +91 8065481676"
    )

    tpl_ok = await send_whatsapp_template_message(
        to_phone=to,
        template_name="payment_link_v1",
        language_code="en_US",
        body_params=[
            patient_name or "Valued Patient",
            service_name or "Consultation",
            doctor_name or "the doctor",
            formatted_amount,
            payment_url,
        ]
    )
    if tpl_ok:
        return True

    return await send_whatsapp_text_message(to_phone=to, message_text=text_msg)


async def send_transfer_handover_alert(
    *,
    staff_phone: str,
    caller_phone: str,
    caller_name: str,
    reason: str,
    summary: str = "",
    language: str = "English",
    clinic_name: str = "Vislon Hospital",
) -> bool:
    """Send immediate WhatsApp context card to the staff member receiving the live call transfer."""
    to = normalize_recipient_msisdn(staff_phone)
    if not to:
        return False

    text_msg = (
        f"🚨 *LIVE CALL TRANSFER — CONTEXT HANDOVER*\n"
        f"🏥 *{clinic_name}*\n\n"
        f"👤 *Caller:* {caller_name or 'Patient'} ({caller_phone})\n"
        f"📋 *Reason for Transfer:* {reason or 'Patient requested human staff'}\n"
        f"{f'📝 *Summary:* {summary}' + chr(10) if summary else ''}"
        f"🌐 *Language:* {language}\n\n"
        f"⚡ *Your phone is ringing now. Please accept the call.*"
    )

    return await send_whatsapp_text_message(to_phone=to, message_text=text_msg)


def _explain(resp) -> None:
    """Turn Meta's opaque error codes into helpful diagnostic logs."""
    hints = {
        131030: "recipient is not in this test number's allow-list — add it in the Meta dashboard",
        132001: "template name/language does not exist on this WABA",
        132000: "wrong number of template parameters",
        131047: "outside the 24h customer-service window — template required for new conversations",
        133010: "phone number not registered",
        190:    "ACCESS TOKEN EXPIRED — test tokens last 24h; use a System User permanent token",
        131026: "message undeliverable (number has no WhatsApp account)",
        368:    "account temporarily blocked for policy violations",
    }
    try:
        err = resp.json().get("error", {})
        code = err.get("code")
        sub = (err.get("error_data") or {}).get("details", "")
        tip = hints.get(code)
        print(f"[WA]   -> code={code} {err.get('message','')} {sub}")
        if tip:
            print(f"[WA]   -> FIX: {tip}")
    except Exception:
        pass
