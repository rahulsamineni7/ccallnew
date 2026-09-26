import urllib.parse
import httpx
import json

class GoogleCalendarIntegration:
    def __init__(self):
        self.enabled = True
        self.base_url = "https://www.googleapis.com/calendar/v3"
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(8.0, connect=3.0),
            limits=httpx.Limits(max_keepalive_connections=15, max_connections=30)
        )

    def _get_client(self) -> httpx.AsyncClient:
        if not hasattr(self, "_client") or self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(8.0, connect=3.0),
                limits=httpx.Limits(max_keepalive_connections=15, max_connections=30)
            )
        return self._client

    def _headers(self, token):
        return {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json"
        }

    async def list_calendars(self, access_token):
        url = "https://www.googleapis.com/calendar/v3/users/me/calendarList"
        try:
            client = self._get_client()
            resp = await client.get(url, headers=self._headers(access_token))
            if resp.status_code == 200:
                data = resp.json()
                return data.get("items", [])
            else:
                text = resp.text
                raise Exception(f"GCal list_calendars failed {resp.status_code}: {text}")
        except Exception as e:
            print(f"[GCAL] list_calendars exception: {e}")
            return []

    async def list_events(self, access_token, time_min_iso, time_max_iso, calendar_id="primary"):
        url = f"{self.base_url}/calendars/{urllib.parse.quote(str(calendar_id), safe='')}/events"
        params = {
            "timeMin": time_min_iso,
            "timeMax": time_max_iso,
            "singleEvents": "true",
            "orderBy": "startTime"
        }
        try:
            client = self._get_client()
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
            client = self._get_client()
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
        url = f"{self.base_url}/calendars/{urllib.parse.quote(str(calendar_id), safe='')}/events"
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
            client = self._get_client()
            resp = await client.post(url, headers=self._headers(access_token), json=payload)
            if resp.status_code == 200 or resp.status_code == 201:
                return resp.json()
            else:
                print(f"[GCAL] insert_event HTTP {resp.status_code}: {resp.text}")
                return None
        except Exception as e:
            print(f"[GCAL] insert_event error: {e}")
            return None

    async def get_event(self, access_token, event_id, calendar_id="primary"):
        url = f"{self.base_url}/calendars/{urllib.parse.quote(str(calendar_id), safe='')}/events/{event_id}"
        try:
            client = self._get_client()
            resp = await client.get(url, headers=self._headers(access_token))
            if resp.status_code == 200:
                return resp.json()
            else:
                print(f"[GCAL] get_event HTTP {resp.status_code}: {resp.text}")
                return None
        except Exception as e:
            print(f"[GCAL] get_event error: {e}")
            return None

    async def patch_event(self, access_token, event_id, start_iso=None, end_iso=None, summary=None, description=None, calendar_id="primary", extended_private=None):
        url = f"{self.base_url}/calendars/{urllib.parse.quote(str(calendar_id), safe='')}/events/{event_id}"
        payload = {}
        if start_iso:
            payload["start"] = {"dateTime": start_iso, "timeZone": "Asia/Kolkata"}
        if end_iso:
            payload["end"] = {"dateTime": end_iso, "timeZone": "Asia/Kolkata"}
        if summary is not None:
            payload["summary"] = summary
        if description is not None:
            payload["description"] = description
        if extended_private is not None:
            payload["extendedProperties"] = {"private": extended_private}
        
        try:
            client = self._get_client()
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
        url = f"{self.base_url}/calendars/{urllib.parse.quote(str(calendar_id), safe='')}/events/{event_id}"
        try:
            client = self._get_client()
            resp = await client.delete(url, headers=self._headers(access_token))
            if resp.status_code in (200, 204, 404, 410):
                return True
            else:
                print(f"[GCAL] delete_event HTTP {resp.status_code}: {resp.text}")
                return False
        except Exception as e:
            print(f"[GCAL] delete_event error: {e}")
            return False

    async def find_event_by_phone(self, access_token, phone, time_min_iso, time_max_iso, calendar_id="primary"):
        url = f"{self.base_url}/calendars/{urllib.parse.quote(str(calendar_id), safe='')}/events"
        params = {
            "timeMin": time_min_iso,
            "timeMax": time_max_iso,
            "singleEvents": "true",
            "orderBy": "startTime",
            "privateExtendedProperty": f"caller_phone={phone}"
        }
        try:
            client = self._get_client()
            resp = await client.get(url, headers=self._headers(access_token), params=params)
            if resp.status_code == 200:
                items = resp.json().get("items", [])
                if items:
                    return items[0]  # Return the soonest upcoming event
                return None
            else:
                print(f"[GCAL] find_event_by_phone HTTP {resp.status_code}: {resp.text}")
                return None
        except Exception as e:
            print(f"[GCAL] find_event_by_phone error: {e}")
            return None

    async def create_calendar(self, access_token, summary, time_zone="Asia/Kolkata"):
        url = f"{self.base_url}/calendars"
        payload = {
            "summary": summary,
            "timeZone": time_zone
        }
        try:
            client = self._get_client()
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
        url = f"{self.base_url}/calendars/{urllib.parse.quote(str(calendar_id), safe='')}"
        try:
            client = self._get_client()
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
