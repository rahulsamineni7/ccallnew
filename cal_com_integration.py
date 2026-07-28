"""Cal.com booking integration — additive layer over Google Calendar.

Activation: set USE_CALCOM=1 in /opt/zyphra/.env plus:
  CALCOM_API_KEY=cal_live_...
  CALCOM_EVENT_TYPE_ID=<id>       (numeric, from event-type URL)
  CALCOM_DEFAULT_EMAIL=...        (clinic email — all bookings use this)
  CALCOM_TIMEZONE=Asia/Kolkata   (default if unset)

When disabled (USE_CALCOM=0 or any creds missing), all functions return None
and the agent falls back silently to the existing Google Calendar path in
agent_groq._execute_tool. Cal.com network/auth errors also return None →
Google Calendar serves the request → caller never knows.
"""
import os
import json
import re
import datetime
import httpx


CALCOM_API_BASE = "https://api.cal.com/v2"


class CalComClient:
    def __init__(self):
        self.api_key = os.environ.get("CALCOM_API_KEY", "").strip()
        self.event_type_id = os.environ.get("CALCOM_EVENT_TYPE_ID", "").strip()
        # Email is required by Cal.com API for every booking. If user doesn't supply
        # one, generate a synthetic per-booking address that doesn't collide and won't
        # ever receive mail. Keeps the user out of email-config.
        self.default_email = os.environ.get("CALCOM_DEFAULT_EMAIL", "").strip()
        self.timezone = os.environ.get("CALCOM_TIMEZONE", "Asia/Kolkata").strip()
        self.use_flag = os.environ.get("USE_CALCOM", "0").strip() == "1"
        # Email no longer required for enable — we'll synthesize per booking
        # We also no longer require a global event_type_id because it can be passed per-booking
        self.enabled = bool(self.use_flag and self.api_key)
        if self.use_flag and not self.enabled:
            missing = []
            if not self.api_key: missing.append("CALCOM_API_KEY")
            print(f"[CALCOM] USE_CALCOM=1 but missing: {','.join(missing)} — disabled")
        elif self.enabled:
            email_mode = "fixed" if self.default_email else "synthetic-per-booking"
            print(f"[CALCOM] Enabled (global_event_type_id={self.event_type_id}, tz={self.timezone}, email={email_mode})")

    def _headers(self, api_version="2024-08-13"):
        # User-Agent is mandatory — Cal.com Cloudflare rejects requests without a real UA
        # with HTTP 403 "error code: 1010". aiohttp's default Python-aiohttp/X UA gets blocked.
        return {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Authorization": f"Bearer {self.api_key}",
            "cal-api-version": api_version,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    @staticmethod
    def _to_utc_iso(start_time_str):
        """Convert local-IST start_time (YYYY-MM-DDTHH:MM:SS or with +05:30) → UTC ISO with Z.
        Cal.com API requires UTC timestamps."""
        if not start_time_str:
            return None
        s = str(start_time_str).strip()
        # Already UTC?
        if s.endswith("Z"):
            return s
        try:
            # Parse various forms
            if "+" in s or s.count("-") > 2:
                dt = datetime.datetime.fromisoformat(s)
            else:
                # Assume IST naïve
                dt = datetime.datetime.fromisoformat(s).replace(
                    tzinfo=datetime.timezone(datetime.timedelta(hours=5, minutes=30))
                )
            return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        except Exception as e:
            print(f"[CALCOM] _to_utc_iso parse error for {s!r}: {e}")
            return None

    async def get_available_slots(self, date_str, event_type_id=None):
        """Returns dict { "HH:MM": "iso_utc_start", ... } of free local-time slots for the date.
        Returns None on error (caller should fall back). Returns {} when no slots exist."""
        if not self.enabled:
            return None
        target_event_type_id = event_type_id or self.event_type_id
        if not target_event_type_id:
            print("[CALCOM] No eventTypeId provided or configured.")
            return None
            
        url = f"{CALCOM_API_BASE}/slots"
        # Cal.com expects UTC range; we ask for the full IST day translated to UTC
        try:
            start_local = datetime.datetime.fromisoformat(f"{date_str}T00:00:00").replace(
                tzinfo=datetime.timezone(datetime.timedelta(hours=5, minutes=30))
            )
            end_local = start_local + datetime.timedelta(days=1)
        except Exception as e:
            print(f"[CALCOM] slots date parse error {date_str!r}: {e}")
            return None
        # Cal.com v2 /slots takes `start` and `end` (not startTime/endTime per v1)
        params = {
            "eventTypeId": target_event_type_id,
            "start": start_local.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "end": end_local.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        }
        try:
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
                resp = await client.get(url, params=params, headers=self._headers("2024-09-04"))
                if resp.status_code != 200:
                    print(f"[CALCOM] slots HTTP {resp.status_code}: {resp.text[:200]}")
                    return None
                data = resp.json()
                raw = data.get("data") or {}
                # Cal.com may key by date or return a flat list — handle both
                if isinstance(raw, dict):
                    slot_list = raw.get(date_str, []) or []
                elif isinstance(raw, list):
                    slot_list = raw
                else:
                    slot_list = []
                # Convert each slot's "time" UTC ISO → "HH:MM" local IST
                out = {}
                for s in slot_list:
                    iso = s.get("time") or s.get("start") if isinstance(s, dict) else s
                    if not iso:
                        continue
                    try:
                        dt_utc = datetime.datetime.fromisoformat(iso.replace("Z", "+00:00"))
                        dt_ist = dt_utc.astimezone(datetime.timezone(datetime.timedelta(hours=5, minutes=30)))
                        out[dt_ist.strftime("%H:%M")] = iso
                    except Exception as e:
                        print(f"[CALCOM] slot iso parse skip {iso!r}: {e}")
                return out
        except httpx.HTTPError as e:
            print(f"[CALCOM] slots client error: {e}")
            return None
        except Exception as e:
            print(f"[CALCOM] slots unexpected error: {e}")
            return None

    async def book(self, customer_name, customer_phone, start_time_local, reason=None, event_type_id=None):
        """Create booking. start_time_local is YYYY-MM-DDTHH:MM:SS in IST (or +05:30).
        Returns booking uid on success, None on failure."""
        if not self.enabled:
            return None
            
        target_event_type_id = event_type_id or self.event_type_id
        if not target_event_type_id:
            print("[CALCOM] book: No eventTypeId provided or configured.")
            return None
            
        start_utc = self._to_utc_iso(start_time_local)
        if not start_utc:
            return None
        # Normalize phone to +91 form for Cal.com if it's 10 raw digits
        phone = re.sub(r"\D", "", str(customer_phone or ""))
        if len(phone) == 10:
            phone = f"+91{phone}"
        elif len(phone) > 0 and not phone.startswith("+"):
            phone = f"+{phone}"
        # Cal.com requires email. Use configured default OR synthesize a per-patient
        # placeholder from the phone number — never receives mail, just satisfies the API.
        digits_only = re.sub(r"\D", "", str(customer_phone or "")) or "unknown"
        attendee_email = self.default_email or f"patient.{digits_only}@aig-ent.local"
        payload = {
            "start": start_utc,
            "eventTypeId": int(target_event_type_id),
            "attendee": {
                "name": str(customer_name or "Patient")[:80],
                "email": attendee_email,
                "phoneNumber": phone,
                "timeZone": self.timezone,
                "language": "en",
            },
            "metadata": {
                "patient_phone": phone,
                "reason": str(reason or "ENT Consultation")[:120],
                "source": "voice-agent",
            },
        }
        url = f"{CALCOM_API_BASE}/bookings"
        try:
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
                resp = await client.post(url, json=payload, headers=self._headers("2024-08-13"))
                body = resp.text
                if resp.status_code not in (200, 201):
                    print(f"[CALCOM] book HTTP {resp.status_code}: {body[:300]}")
                    return None
                try:
                    data = json.loads(body)
                except Exception:
                    print(f"[CALCOM] book non-JSON: {body[:200]}")
                    return None
                inner = data.get("data") or {}
                uid = inner.get("uid") or inner.get("id") or inner.get("bookingUid")
                if uid:
                    print(f"[CALCOM] booked uid={uid} for {customer_name!r} at {start_utc}")
                else:
                    print(f"[CALCOM] book OK but no uid: {body[:300]}")
                return uid
        except httpx.HTTPError as e:
            print(f"[CALCOM] book client error: {e}")
            return None
        except Exception as e:
            print(f"[CALCOM] book unexpected error: {e}")
            return None

    async def get_bookings_for_date(self, date_str, event_type_id=None):
        """Fetch all upcoming bookings for a specific date (YYYY-MM-DD IST).
        Returns a list of parsed bookings:
        [{"uid": ..., "start_time": ..., "patient_name": ..., "patient_phone": ...}, ...]"""
        if not self.enabled:
            return []
            
        target_event_type_id = event_type_id or self.event_type_id
        if not target_event_type_id:
            print("[CALCOM] get_bookings: No eventTypeId provided or configured.")
            return []
        
        try:
            start_local = datetime.datetime.fromisoformat(f"{date_str}T00:00:00").replace(
                tzinfo=datetime.timezone(datetime.timedelta(hours=5, minutes=30))
            )
            end_local = start_local + datetime.timedelta(days=1)
        except Exception as e:
            print(f"[CALCOM] get_bookings date parse error {date_str!r}: {e}")
            return []

        url = f"{CALCOM_API_BASE}/bookings"
        # Cal.com v2 requires an array of statuses. 
        # Using status[]=upcoming (or upcoming/pending) depending on query schema.
        # It's safer to just fetch without status and filter in-memory since volume is low per day.
        params = {
            "eventTypeId": target_event_type_id,
            "status": "upcoming"
        }
        
        try:
            async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
                resp = await client.get(url, params=params, headers=self._headers("2024-08-13"))
                if resp.status_code != 200:
                    print(f"[CALCOM] get_bookings HTTP {resp.status_code}: {resp.text[:200]}")
                    return []
                
                data = resp.json().get("data", [])
                
                parsed = []
                for b in data:
                    start_utc = b.get("start")
                    if not start_utc: continue
                    
                    try:
                        b_start = datetime.datetime.fromisoformat(start_utc.replace("Z", "+00:00"))
                    except:
                        continue
                        
                    # Only include bookings on the specific date
                    if start_local <= b_start < end_local:
                        uid = b.get("uid") or b.get("id")
                        attendees = b.get("attendees", [])
                        if not attendees and b.get("attendee"):
                            attendees = [b.get("attendee")]
                            
                        if attendees:
                            name = attendees[0].get("name", "Patient")
                            phone = attendees[0].get("phoneNumber", "") or attendees[0].get("phone", "")
                            # Fallback to metadata if phoneNumber is not directly accessible
                            if not phone and b.get("metadata"):
                                phone = b["metadata"].get("patient_phone", "")
                                
                            parsed.append({
                                "uid": uid,
                                "start_time": start_utc,
                                "patient_name": name,
                                "patient_phone": phone
                            })
                
                return parsed
        except Exception as e:
            print(f"[CALCOM] get_bookings error: {e}")
            return []

    async def sync_schedule_overrides(self, overrides_list):
        """Pushes availability overrides to the default Cal.com schedule."""
        if not self.enabled:
            return False
            
        url_schedules = f"{CALCOM_API_BASE}/schedules"
        
        try:
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
                # 1. Get the default schedule
                resp = await client.get(url_schedules, headers=self._headers("2024-06-11"))
                if resp.status_code != 200:
                    print(f"[CALCOM] GET schedules failed: {resp.text}")
                    return False
                
                schedules = resp.json().get("data", [])
                if not schedules:
                    print("[CALCOM] No schedules found to update.")
                    return False
                    
                # Find the default one or just use the first one
                target_schedule = next((s for s in schedules if s.get("isDefault")), schedules[0])
                schedule_id = target_schedule["id"]
                
                # 2. Format overrides
                cal_overrides = []
                for override in overrides_list:
                    cal_override = {
                        "date": override.get("date")
                    }
                    if override.get("all_day"):
                        cal_override["startTime"] = "00:00"
                        cal_override["endTime"] = "23:59"
                    else:
                        cal_override["startTime"] = override.get("start")
                        cal_override["endTime"] = override.get("end")
                    cal_overrides.append(cal_override)
                
                # 3. Patch the schedule
                patch_url = f"{url_schedules}/{schedule_id}"
                patch_data = {"overrides": cal_overrides}
                
                patch_resp = await client.patch(patch_url, json=patch_data, headers=self._headers("2024-06-11"))
                if patch_resp.status_code not in (200, 201):
                    print(f"[CALCOM] PATCH schedule failed: {patch_resp.text}")
                    return False
                    
                print(f"[CALCOM] Successfully synced {len(cal_overrides)} overrides to schedule {schedule_id}")
                return True
                
        except Exception as e:
            print(f"[CALCOM] sync_schedule_overrides error: {e}")
            return False

# Module-level singleton — env is read once at import time.
# To reload after .env change, restart the service (already standard).
calcom = CalComClient()
