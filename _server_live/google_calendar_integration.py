import httpx
import json

class GoogleCalendarIntegration:
    def __init__(self):
        self.enabled = True
        self.base_url = "https://www.googleapis.com/calendar/v3"

    def _headers(self, token):
        return {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json"
        }

    async def list_events(self, access_token, time_min_iso, time_max_iso, calendar_id="primary"):
        url = f"{self.base_url}/calendars/{calendar_id}/events"
        params = {
            "timeMin": time_min_iso,
            "timeMax": time_max_iso,
            "singleEvents": "true",
            "orderBy": "startTime"
        }
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(url, headers=self._headers(access_token), params=params)
                if resp.status_code == 200:
                    return resp.json().get("items", [])
                else:
                    print(f"[GCAL] list_events HTTP {resp.status_code}: {resp.text}")
                    return []
        except Exception as e:
            print(f"[GCAL] list_events error: {e}")
            return []

    async def query_freebusy(self, access_token, time_min_iso, time_max_iso, calendar_id="primary"):
        url = f"{self.base_url}/freeBusy"
        payload = {
            "timeMin": time_min_iso,
            "timeMax": time_max_iso,
            "timeZone": "Asia/Kolkata",
            "items": [{"id": calendar_id}]
        }
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(url, headers=self._headers(access_token), json=payload)
                if resp.status_code == 200:
                    data = resp.json()
                    cals = data.get("calendars", {})
                    cal_data = cals.get(calendar_id, {})
                    return cal_data.get("busy", [])
                else:
                    print(f"[GCAL] freebusy HTTP {resp.status_code}: {resp.text}")
                    return []
        except Exception as e:
            print(f"[GCAL] freebusy error: {e}")
            return []

    async def insert_event(self, access_token, summary, description, start_iso, end_iso, extended_private, calendar_id="primary"):
        url = f"{self.base_url}/calendars/{calendar_id}/events"
        payload = {
            "summary": summary,
            "description": description,
            "start": {
                "dateTime": start_iso,
                "timeZone": "Asia/Kolkata"
            },
            "end": {
                "dateTime": end_iso,
                "timeZone": "Asia/Kolkata"
            },
            "extendedProperties": {
                "private": extended_private
            }
        }
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(url, headers=self._headers(access_token), json=payload)
                if resp.status_code == 200 or resp.status_code == 201:
                    return resp.json()
                else:
                    print(f"[GCAL] insert_event HTTP {resp.status_code}: {resp.text}")
                    return None
        except Exception as e:
            print(f"[GCAL] insert_event error: {e}")
            return None

    async def patch_event(self, access_token, event_id, start_iso=None, end_iso=None, calendar_id="primary"):
        url = f"{self.base_url}/calendars/{calendar_id}/events/{event_id}"
        payload = {}
        if start_iso:
            payload["start"] = {"dateTime": start_iso, "timeZone": "Asia/Kolkata"}
        if end_iso:
            payload["end"] = {"dateTime": end_iso, "timeZone": "Asia/Kolkata"}
            
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.patch(url, headers=self._headers(access_token), json=payload)
                if resp.status_code == 200:
                    return resp.json()
                else:
                    print(f"[GCAL] patch_event HTTP {resp.status_code}: {resp.text}")
                    return None
        except Exception as e:
            print(f"[GCAL] patch_event error: {e}")
            return None

    async def delete_event(self, access_token, event_id, calendar_id="primary"):
        url = f"{self.base_url}/calendars/{calendar_id}/events/{event_id}"
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.delete(url, headers=self._headers(access_token))
                if resp.status_code in (200, 204, 404, 410):
                    return True
                else:
                    print(f"[GCAL] delete_event HTTP {resp.status_code}: {resp.text}")
                    return False
        except Exception as e:
            print(f"[GCAL] delete_event error: {e}")
            return False

    async def get_event(self, access_token, event_id, calendar_id="primary"):
        """Fetch a single event by ID. Returns the event dict, or None if not found/deleted."""
        url = f"{self.base_url}/calendars/{calendar_id}/events/{event_id}"
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(url, headers=self._headers(access_token))
                if resp.status_code == 200:
                    ev = resp.json()
                    # Cancelled events still return 200 with status=cancelled — treat as gone
                    if ev.get("status") == "cancelled":
                        return None
                    return ev
                elif resp.status_code in (404, 410):
                    return None
                else:
                    print(f"[GCAL] get_event HTTP {resp.status_code}: {resp.text[:200]}")
                    return None
        except Exception as e:
            print(f"[GCAL] get_event error: {e}")
            return None

    async def find_event_by_phone(self, access_token, phone, time_min_iso, time_max_iso, calendar_id="primary"):
        """Find upcoming event for a caller. Tries three strategies in order:
        1. extendedProperties.private.caller_phone (events we booked ourselves)
        2. Free-text search via `q` param (phone in summary/description/attendees)
        3. Full list scan matching last-10-digits of phone in event fields

        Returns the soonest matching event, or None.
        """
        import re as _re
        digits = _re.sub(r'\D', '', str(phone or ""))
        last10 = digits[-10:] if len(digits) >= 10 else digits
        url = f"{self.base_url}/calendars/{calendar_id}/events"
        base_params = {
            "timeMin": time_min_iso,
            "timeMax": time_max_iso,
            "singleEvents": "true",
            "orderBy": "startTime",
        }

        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                # Strategy 1: extendedProperty (fastest, exact)
                p1 = dict(base_params, privateExtendedProperty=f"caller_phone={phone}")
                r1 = await client.get(url, headers=self._headers(access_token), params=p1)
                if r1.status_code == 200:
                    items = r1.json().get("items", [])
                    if items:
                        return items[0]
                else:
                    print(f"[GCAL] find_event_by_phone strat1 HTTP {r1.status_code}: {r1.text[:200]}")

                # Strategy 2: free-text search on last-10 digits
                if last10:
                    p2 = dict(base_params, q=last10)
                    r2 = await client.get(url, headers=self._headers(access_token), params=p2)
                    if r2.status_code == 200:
                        for it in r2.json().get("items", []):
                            blob = " ".join(str(it.get(k, "")) for k in ("summary", "description", "location"))
                            attendee_blob = " ".join(a.get("email", "") for a in it.get("attendees", []) if isinstance(a, dict))
                            if last10 in _re.sub(r'\D', '', blob + attendee_blob):
                                return it
                    else:
                        print(f"[GCAL] find_event_by_phone strat2 HTTP {r2.status_code}: {r2.text[:200]}")

                # Strategy 3: full range scan (upper-bound cost bounded by timeMin/timeMax window)
                r3 = await client.get(url, headers=self._headers(access_token), params=base_params)
                if r3.status_code == 200 and last10:
                    for it in r3.json().get("items", []):
                        blob = " ".join(str(it.get(k, "")) for k in ("summary", "description", "location"))
                        attendee_blob = " ".join(a.get("email", "") for a in it.get("attendees", []) if isinstance(a, dict))
                        ep = it.get("extendedProperties", {}).get("private", {}) or {}
                        ep_blob = " ".join(str(v) for v in ep.values())
                        if last10 in _re.sub(r'\D', '', blob + attendee_blob + ep_blob):
                            return it

                return None
        except Exception as e:
            print(f"[GCAL] find_event_by_phone error: {e}")
            return None

    async def find_event(self, access_token, phone=None, target_date=None, target_time=None,
                         calendar_id="primary", customer_name=None, window_days=90):
        """Robust event lookup — verify an appointment exists using ANY combination of:
        phone, exact date (YYYY-MM-DD), exact time (HH:MM 24h), or customer name.

        Returns the best-matching event or None. Scans a wider window than find_event_by_phone
        and matches on multiple fields so events booked outside this system are still found.

        Args:
          target_date: "YYYY-MM-DD" IST (optional narrow filter)
          target_time: "HH:MM" 24-hour IST (optional narrow filter, ±30min tolerance)
        """
        import re as _re
        from datetime import datetime, timedelta, timezone

        IST = timezone(timedelta(hours=5, minutes=30))
        now_ist = datetime.now(IST)

        # Build search window: if target_date given, narrow to that day; else wide window.
        if target_date:
            try:
                d = datetime.strptime(target_date, "%Y-%m-%d").date()
                time_min = datetime.combine(d, datetime.min.time(), tzinfo=IST).isoformat()
                time_max = datetime.combine(d, datetime.max.time(), tzinfo=IST).isoformat()
            except ValueError:
                time_min = now_ist.isoformat()
                time_max = (now_ist + timedelta(days=window_days)).isoformat()
        else:
            time_min = now_ist.isoformat()
            time_max = (now_ist + timedelta(days=window_days)).isoformat()

        digits = _re.sub(r'\D', '', str(phone or ""))
        last10 = digits[-10:] if len(digits) >= 10 else digits
        name_low = (customer_name or "").strip().lower()

        url = f"{self.base_url}/calendars/{calendar_id}/events"
        params = {
            "timeMin": time_min,
            "timeMax": time_max,
            "singleEvents": "true",
            "orderBy": "startTime",
            "maxResults": 250,
        }
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                r = await client.get(url, headers=self._headers(access_token), params=params)
                if r.status_code != 200:
                    print(f"[GCAL] find_event HTTP {r.status_code}: {r.text[:200]}")
                    return None
                items = r.json().get("items", [])
        except Exception as e:
            print(f"[GCAL] find_event error: {e}")
            return None

        # Parse target_time to compare against event start
        target_hm = None
        if target_time:
            m = _re.match(r'^(\d{1,2}):(\d{2})', target_time)
            if m:
                target_hm = (int(m.group(1)), int(m.group(2)))

        candidates = []
        for it in items:
            score = 0
            reasons = []

            # Phone match
            if last10:
                blob = " ".join(str(it.get(k, "")) for k in ("summary", "description", "location"))
                attendee_blob = " ".join(a.get("email", "") for a in it.get("attendees", []) if isinstance(a, dict))
                ep = it.get("extendedProperties", {}).get("private", {}) or {}
                ep_blob = " ".join(str(v) for v in ep.values())
                all_digits = _re.sub(r'\D', '', blob + attendee_blob + ep_blob)
                if last10 in all_digits:
                    score += 3
                    reasons.append("phone")

            # Name match (fuzzy — token intersection)
            if name_low:
                blob_low = " ".join(str(it.get(k, "")) for k in ("summary", "description")).lower()
                name_tokens = [t for t in _re.split(r'\W+', name_low) if len(t) >= 3]
                if name_tokens and any(tok in blob_low for tok in name_tokens):
                    score += 2
                    reasons.append("name")

            # Time match (±30min tolerance)
            if target_hm is not None:
                start_iso = (it.get("start") or {}).get("dateTime") or ""
                if start_iso:
                    try:
                        st = datetime.fromisoformat(start_iso.replace("Z", "+00:00")).astimezone(IST)
                        diff_min = abs((st.hour - target_hm[0]) * 60 + (st.minute - target_hm[1]))
                        if diff_min <= 30:
                            score += 2
                            reasons.append(f"time(Δ{diff_min}m)")
                    except Exception:
                        pass

            # If NO filters were provided, phone alone is enough. Otherwise require ≥1 match.
            if score > 0:
                candidates.append((score, reasons, it))

        if not candidates:
            return None

        # Highest score wins; ties broken by earliest start
        candidates.sort(key=lambda c: (-c[0], (c[2].get("start") or {}).get("dateTime") or ""))
        top_score, top_reasons, top_event = candidates[0]
        print(f"[GCAL] find_event matched on {top_reasons} (score={top_score}, event={top_event.get('id')})")
        return top_event

    async def create_calendar(self, access_token, summary, time_zone="Asia/Kolkata"):
        url = f"{self.base_url}/calendars"
        payload = {
            "summary": summary,
            "timeZone": time_zone
        }
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(url, headers=self._headers(access_token), json=payload)
                if resp.status_code == 200 or resp.status_code == 201:
                    return resp.json().get("id")
                else:
                    print(f"[GCAL] create_calendar HTTP {resp.status_code}: {resp.text}")
                    return None
        except Exception as e:
            print(f"[GCAL] create_calendar error: {e}")
            return None

    async def delete_calendar(self, access_token, calendar_id):
        url = f"{self.base_url}/calendars/{calendar_id}"
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.delete(url, headers=self._headers(access_token))
                if resp.status_code in (200, 204, 404, 410):
                    return True
                else:
                    print(f"[GCAL] delete_calendar HTTP {resp.status_code}: {resp.text}")
                    return False
        except Exception as e:
            print(f"[GCAL] delete_calendar error: {e}")
            return False

gcal_client = GoogleCalendarIntegration()
