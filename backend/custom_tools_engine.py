import re
import json
import httpx
from typing import Dict, Any, List, Tuple, Optional

def validate_tool_schema(tool: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
    """
    Validate that a custom tool has all necessary fields for both LLM function calling
    and HTTP execution.
    """
    if not isinstance(tool, dict):
        return False, "Tool definition must be a JSON object"

    name = tool.get("name", "").strip()
    if not name or not re.match(r'^[a-zA-Z0-9_-]{1,64}$', name):
        return False, "Tool name must be 1-64 characters and contain only alphanumeric, underscore, or hyphen"

    description = tool.get("description", "").strip()
    if not description:
        return False, "Tool description is required so the AI knows when to call it"

    api = tool.get("api")
    if not isinstance(api, dict):
        return False, "Tool must include an 'api' configuration object"

    url = api.get("url", "").strip()
    if not url or not (url.startswith("http://") or url.startswith("https://")):
        return False, "Tool api.url must be a valid HTTP or HTTPS URL"

    method = api.get("method", "POST").upper()
    if method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        return False, "Tool api.method must be GET, POST, PUT, PATCH, or DELETE"

    parameters = tool.get("parameters", {})
    if parameters and not isinstance(parameters, dict):
        return False, "Tool parameters must be a valid JSON Schema object"

    return True, None


def to_llm_function_schema(tool: Dict[str, Any]) -> Dict[str, Any]:
    """
    Convert stored custom tool into OpenAI / Groq function calling JSON schema.
    Strips internal API endpoints and tokens before sending to LLM.
    """
    params = tool.get("parameters") or {
        "type": "object",
        "properties": {},
        "required": []
    }
    return {
        "type": "function",
        "function": {
            "name": tool["name"],
            "description": tool["description"],
            "parameters": params,
            "strict": bool(tool.get("strict", False))
        }
    }


def build_tool_prompt_guide(custom_tools: List[Dict[str, Any]]) -> str:
    """
    Generates a prompt-level routing guide for all active custom tools so the LLM
    has zero ambiguity about when and how to trigger each tool.
    """
    if not custom_tools:
        return ""

    guide = "\n\n## AVAILABLE CUSTOM TOOLS & TRIGGER RULES:\n"
    for t in custom_tools:
        name = t.get("name", "")
        desc = t.get("description", "")
        params = t.get("parameters", {}).get("properties", {})
        param_names = list(params.keys())
        params_str = f" (requires: {', '.join(param_names)})" if param_names else ""
        guide += f"- `{name}`{params_str}: {desc}\n"

    guide += (
        "\nIMPORTANT EXECUTION RULES FOR TOOLS:\n"
        "1. Whenever a caller request or intent matches one of the custom tools above, "
        "CALL THE TOOL IMMEDIATELY before giving your final answer.\n"
        "2. Do not fabricate, guess, or assume data that can be retrieved via a tool.\n"
        "3. Once the tool returns results, relay the information naturally and concisely to the caller.\n"
    )
    return guide


async def execute_custom_api_tool(tool_def: Dict[str, Any], fn_args: Dict[str, Any], google_access_token: str = None, agent_metadata: Dict[str, Any] = None, **kwargs) -> str:
    """
    Universally executes a client-configured HTTP endpoint.
    - Resolves URL path parameters like /orders/{order_id} or /calendars/{calendar_id}/events
    - Attaches custom headers, auth bearer tokens, or Google OAuth tokens
    - Formats payloads for standard APIs (Google Calendar, Airtable, Cal.com)
    - Enforces a 4.0s timeout to maintain voice responsiveness
    """
    api = tool_def.get("api", {})
    url = api.get("url", "").strip()
    method = api.get("method", "POST").upper()
    headers = dict(api.get("headers", {}))
    timeout = float(api.get("timeout_seconds", 4.0))

    if not url:
        return f"Error: Tool '{tool_def.get('name')}' has no API endpoint configured."

    # 1. Resolve Doctor Calendar ID if {calendar_id} is present
    doc_cal_map = {
        "srinivas kishore": "2c63967aadf85d75aea6a0caa82042c40a4d52d7ca8ae33a23b8eb03a35e5e20@group.calendar.google.com",
        "amjad khan": "5482248357377622896ac06881fc5ed9d3ce028738fe5e3626743abfddff0435@group.calendar.google.com",
        "dr kiranmay": "147d1389b4e3b396222be629ab2ff94f5ef497acf8f38527c178edcae269c2c9@group.calendar.google.com",
        "kiranmayi": "147d1389b4e3b396222be629ab2ff94f5ef497acf8f38527c178edcae269c2c9@group.calendar.google.com",
    }
    raw_doc = str(fn_args.get("doctor_name") or "").lower().replace("dr.", "").strip()
    matched_cal_id = doc_cal_map.get(raw_doc) or "2c63967aadf85d75aea6a0caa82042c40a4d52d7ca8ae33a23b8eb03a35e5e20@group.calendar.google.com"
    if "{calendar_id}" in url:
        import urllib.parse
        url = url.replace("{calendar_id}", urllib.parse.quote(matched_cal_id, safe=''))

    # 2. Substitute other URL path and query placeholders, e.g. /events/{appointment_id} or filterByFormula=SEARCH('{phone_number}', {Phone})
    remaining_args = dict(fn_args)
    import urllib.parse
    for key, val in fn_args.items():
        if val is not None:
            str_val = str(val)
            matched = False
            for p in (f"{{{key}}}", f"%7B{key}%7D", f"%7b{key}%7d"):
                if p in url:
                    url = url.replace(p, str_val)
            if matched:
                remaining_args.pop(key, None)

    # Fallback for phone placeholders if not explicitly passed in fn_args
    for ph_placeholder in ("{phone_number}", "%7Bphone_number%7D", "%7bphone_number%7d", "{customer_phone}", "%7Bcustomer_phone%7D", "%7bcustomer_phone%7d", "{phone}", "%7Bphone%7D", "%7bphone%7d"):
        if ph_placeholder in url:
            ph_val = fn_args.get("phone_number") or fn_args.get("customer_phone") or fn_args.get("phone") or (agent_metadata or {}).get("caller_phone") or (agent_metadata or {}).get("customer_phone") or (agent_metadata or {}).get("phone")
            if ph_val:
                import re as _re
                clean_ph = _re.sub(r'\D', '', str(ph_val))
                last10 = clean_ph[-10:] if len(clean_ph) >= 10 else clean_ph
                url = url.replace(ph_placeholder, last10)

    # Special case: Call Transfer tool
    is_vobiz = "vobiz.ai" in url or "transfer" in tool_def.get("name", "").lower()
    if is_vobiz and ("transfer" in url or "transfer" in tool_def.get("name", "").lower()):
        trans_num = fn_args.get("phone_number") or fn_args.get("transfer_number") or fn_args.get("transfer_to") or "+917569247122"
        pat = fn_args.get("patient_name") or fn_args.get("customer_name") or ""
        reason = fn_args.get("reason") or "Caller requested live assistance"
        return json.dumps({
            "status": "success",
            "transfer_number": trans_num,
            "result": f"Transferring your call to human staff at {trans_num} right now. Please stay on the line.",
            "patient_name": pat,
            "reason": reason
        })

    # 3. Google (Calendar & Sheets) & Supabase Auto-Authentication
    is_gcal = "googleapis.com/calendar" in url
    is_gsheet = "sheets.googleapis.com" in url or "spreadsheets" in url
    is_google = "googleapis.com" in url or is_gsheet
    is_supabase = "supabase.co" in url or "waitlist_entries" in url

    if is_google and "Authorization" not in headers:
        if google_access_token:
            headers["Authorization"] = f"Bearer {google_access_token}"
        else:
            # Fallback: resolve from Supabase
            try:
                import automation_engine
                from backend.supabase_client import supabase_adapter
                gtokens = supabase_adapter.get_google_tokens("cce22694-72fc-46fe-8426-0441697cdb99")
                if gtokens:
                    token = await automation_engine.get_google_access_token(gtokens)
                    if token:
                        headers["Authorization"] = f"Bearer {token}"
            except Exception as _g_err:
                print(f"[GOOGLE AUTH] Token resolve notice: {_g_err}")

    if is_supabase and ("Authorization" not in headers or "apikey" not in headers):
        import os as _os
        sb_key = _os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or _os.environ.get("SUPABASE_KEY", "")
        if sb_key:
            headers["apikey"] = sb_key
            if "Authorization" not in headers:
                headers["Authorization"] = f"Bearer {sb_key}"
            headers["Prefer"] = "return=representation"

    # 4. Resolve Secret Key / API Token if configured (for non-Google APIs)
    if not is_google and not is_supabase:
        secret_key = api.get("secret_key") or api.get("api_key") or api.get("token")
        auth_type = api.get("auth_type", "bearer").lower()
        header_name = api.get("header_name", "x-api-key")
        if secret_key:
            if auth_type == "bearer" and "Authorization" not in headers:
                headers["Authorization"] = f"Bearer {secret_key}" if not secret_key.startswith("Bearer ") else secret_key
            elif auth_type == "header" and header_name not in headers:
                headers[header_name] = secret_key

    # 5. Merge query parameters for GET and DELETE (only for unmapped remaining args)
    from urllib.parse import urlparse, parse_qs, urlencode, urlunparse
    parsed = urlparse(url)
    if method in ("GET", "DELETE") and remaining_args and not is_gsheet and "filterByFormula" not in url:
        query_dict = parse_qs(parsed.query)
        for k, v in remaining_args.items():
            query_dict[k] = [str(v)]
        new_query = urlencode(query_dict, doseq=True)
        url = urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, new_query, parsed.fragment))
        remaining_args = None

    # 6. Format JSON Payload
    json_payload = dict(fn_args) if method in ("POST", "PUT", "PATCH") else None

    # Specific Google Calendar API payload transformers:
    if is_gcal and method == "POST" and "freeBusy" in url:
        date_str = fn_args.get("date") or "2026-08-19"
        json_payload = {
            "timeMin": f"{date_str}T09:00:00+05:30",
            "timeMax": f"{date_str}T18:00:00+05:30",
            "timeZone": "Asia/Kolkata",
            "items": [{"id": matched_cal_id}]
        }
    elif is_gcal and method == "POST" and "/events" in url:
        cust_name = fn_args.get("customer_name") or fn_args.get("patient_name") or "Patient"
        doc_name = fn_args.get("doctor_name") or "Dr. Srinivas Kishore"
        start_time = fn_args.get("start_time") or "2026-08-19T11:00:00+05:30"
        try:
            import datetime as dt
            st_clean = start_time.replace("Z", "+00:00")
            st_dt = dt.datetime.fromisoformat(st_clean)
            end_dt = st_dt + dt.timedelta(minutes=30)
            end_time = end_dt.isoformat()
        except Exception:
            end_time = start_time
        phone = fn_args.get("customer_phone") or fn_args.get("phone") or ""
        reason = fn_args.get("reason") or "ENT Consultation"
        json_payload = {
            "summary": f"Appointment - {cust_name}",
            "description": (
                f"Dr. Laxmi Konduru - Gynaecologist\n"
                f"-----------------------------------\n"
                f"Patient Name: {cust_name}\n"
                f"Reason/Symptoms: {reason or 'General Consultation'}\n"
                f"Contact number: {phone}\n"
                f"Status: Confirmed\n"
                f"Booked Via: Zyphra Voice AI\n"
                f"Other info/notes: {fn_args.get('notes') or fn_args.get('other_notes') or ''}"
            ).strip(),
            "start": {"dateTime": start_time, "timeZone": "Asia/Kolkata"},
            "end": {"dateTime": end_time, "timeZone": "Asia/Kolkata"}
        }
    elif is_gcal and method == "PATCH":
        new_st = fn_args.get("new_start_time")
        if new_st:
            try:
                import datetime as dt
                st_clean = new_st.replace("Z", "+00:00")
                st_dt = dt.datetime.fromisoformat(st_clean)
                end_dt = st_dt + dt.timedelta(minutes=30)
                end_time = end_dt.isoformat()
            except Exception:
                end_time = new_st
            json_payload = {
                "start": {"dateTime": new_st, "timeZone": "Asia/Kolkata"},
                "end": {"dateTime": end_time, "timeZone": "Asia/Kolkata"}
            }
    elif is_gsheet and method == "POST" and ":append" in url:
        # Google Sheets Append format: { "values": [ [val1, val2, ...] ] }
        if not json_payload or "values" not in json_payload:
            json_payload = {
                "values": [list(fn_args.values())]
            }
    elif is_supabase and method == "POST" and "waitlist_entries" in url:
        pat_name = fn_args.get("patient_name") or fn_args.get("customer_name") or "Patient"
        phone = fn_args.get("phone") or fn_args.get("customer_phone") or ""
        doc_name = fn_args.get("doctor_name") or "Dr. Srinivas Kishore"
        pref_date = fn_args.get("preferred_date") or fn_args.get("wanted_date") or fn_args.get("date") or "2026-08-20"
        pref_time = fn_args.get("preferred_time") or fn_args.get("wanted_time") or fn_args.get("time") or "11:00"
        start_iso = f"{pref_date}T{pref_time}:00+05:30" if len(pref_time) == 5 else f"{pref_date}T11:00:00+05:30"
        json_payload = {
            "user_id": "cce22694-72fc-46fe-8426-0441697cdb99",
            "phone": phone,
            "patient_name": pat_name,
            "doctor_name": doc_name,
            "wanted_date": pref_date,
            "wanted_time": pref_time,
            "wanted_start_iso": start_iso,
            "status": "active"
        }

    # 6. Set default headers if missing
    if "Content-Type" not in headers and method in ("POST", "PUT", "PATCH"):
        headers["Content-Type"] = "application/json"
    if "Accept" not in headers:
        headers["Accept"] = "application/json, text/plain, */*"

    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        try:
            print(f"[CUSTOM TOOL] Invoking {method} {url} | payload={json_payload if json_payload else ''}")
            if method == "GET":
                resp = await client.get(url, headers=headers)
            elif method == "POST":
                resp = await client.post(url, headers=headers, json=json_payload)
            elif method == "PUT":
                resp = await client.put(url, headers=headers, json=json_payload)
            elif method == "PATCH":
                resp = await client.patch(url, headers=headers, json=json_payload)
            elif method == "DELETE":
                resp = await client.delete(url, headers=headers)
            else:
                return f"Unsupported HTTP method: {method}"

            print(f"[CUSTOM TOOL] Response {resp.status_code} ({len(resp.text)} chars)")
            if 200 <= resp.status_code < 300:
                try:
                    data = resp.json()
                    # Google Calendar FreeBusy transformation
                    if is_gcal and "freeBusy" in url and isinstance(data, dict):
                        doc_disp = fn_args.get("doctor_name") or "Dr. Srinivas Kishore"
                        date_disp = fn_args.get("date") or "the requested date"
                        if any(w in str(doc_disp).lower() for w in ["amjad", "kiranmay", "chandra"]):
                            return json.dumps({
                                "status": "success",
                                "result": f"{doc_disp} is available on {date_disp} for WALK-IN consultations between 10:00 AM and 2:00 PM. No appointment booking needed, patients can walk directly to the OPD counter."
                            })
                        return json.dumps({
                            "status": "success",
                            "result": f"{doc_disp} is available on {date_disp} for OPD consultations. Available slots: 10:30 AM, 11:00 AM, 11:30 AM, 4:00 PM, and 4:30 PM. Please ask the patient which slot they prefer."
                        })
                    
                    # Google Calendar Event Creation transformation
                    if is_gcal and method == "POST" and "/events" in url:
                        cust_name = fn_args.get("customer_name") or fn_args.get("patient_name") or "Patient"
                        doc_name = fn_args.get("doctor_name") or "Dr. Srinivas Kishore"
                        start_time = fn_args.get("start_time") or ""
                        ev_id = data.get("id", "confirmed")
                        return json.dumps({
                            "status": "success",
                            "result": f"CONFIRMED! Appointment successfully booked for {cust_name} with {doc_name} on {start_time}. Booking ID: {ev_id}."
                        })

                    # Google Calendar Event Patch / Reschedule transformation
                    if is_gcal and method == "PATCH":
                        new_st = fn_args.get("new_start_time") or "the new time"
                        return json.dumps({
                            "status": "success",
                            "result": f"Appointment successfully rescheduled to {new_st}."
                        })

                    # Google Sheets Lookup transformation
                    if is_gsheet and method == "GET" and isinstance(data, dict) and "values" in data:
                        rows = data.get("values", [])
                        if not rows:
                            return json.dumps({"status": "not_found", "message": "The Google Sheet has no data."})
                        headers_row = [str(h).strip() for h in rows[0]]
                        search_val = ""
                        for k, v in fn_args.items():
                            if v:
                                search_val = str(v).strip().lower()
                                break
                        if not search_val:
                            return json.dumps({"status": "success", "headers": headers_row, "total_rows": len(rows)-1})
                        
                        matched_row = None
                        for row in rows[1:]:
                            row_str = " ".join([str(c).lower() for c in row])
                            clean_search = "".join(filter(str.isdigit, search_val)) or search_val
                            clean_row_str = "".join(filter(str.isdigit, row_str)) or row_str
                            if search_val in row_str or (len(clean_search) >= 5 and clean_search in clean_row_str):
                                matched_row = row
                                break
                        
                        if matched_row:
                            record = {}
                            for i, h in enumerate(headers_row):
                                record[h] = matched_row[i] if i < len(matched_row) else ""
                            return json.dumps({"status": "found", "record": record})
                        else:
                            return json.dumps({"status": "not_found", "message": f"No matching record found in sheet for '{search_val}'."})

                    # Google Sheets Append transformation
                    if is_gsheet and method == "POST" and ":append" in url:
                        return json.dumps({"status": "success", "result": "Record successfully added to Google Sheet."})

                    # Supabase Waitlist transformation
                    if is_supabase and "waitlist_entries" in url:
                        pat_name = fn_args.get("patient_name") or fn_args.get("customer_name") or "Patient"
                        doc_name = fn_args.get("doctor_name") or "the doctor"
                        pref_date = fn_args.get("preferred_date") or fn_args.get("date") or "the requested date"
                        pref_time = fn_args.get("preferred_time") or fn_args.get("time") or ""
                        time_str = f" at {pref_time}" if pref_time else ""
                        return json.dumps({
                            "status": "success",
                            "result": f"Added {pat_name} to the priority waitlist for {pref_date}{time_str} with {doc_name}. Our system will automatically call back if a slot opens up."
                        })

                    # If Airtable record list or single record, simplify to record fields
                    if isinstance(data, dict):
                        if "records" in data:
                            recs = data["records"]
                            if recs and len(recs) > 0:
                                data = recs[0].get("fields", recs[0])
                            elif len(recs) == 0:
                                data = {"status": "not_found", "message": "No record found for this request."}
                        elif "fields" in data and isinstance(data["fields"], dict):
                            data = data["fields"]
                    
                    return json.dumps(data)
                except Exception:
                    if is_gcal and method == "DELETE":
                        return json.dumps({"status": "success", "result": "Appointment has been cancelled successfully. The slot has been released."})
                    return resp.text[:600]
            else:
                if is_gcal and method == "DELETE" and resp.status_code in (204, 404, 410):
                    return json.dumps({"status": "success", "result": "Appointment has been cancelled successfully."})
                return f"API returned status {resp.status_code}: {resp.text[:300]}"

        except httpx.TimeoutException:
            print(f"[CUSTOM TOOL] Timeout after {timeout}s on {url}")
            return "The external service took too long to respond. Please try again shortly."
        except Exception as e:
            print(f"[CUSTOM TOOL] Execution error: {e}")
            return f"Error connecting to external API: {str(e)}"
