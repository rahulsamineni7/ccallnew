import os
import json
import datetime
from typing import Optional

def format_12h(time_str: str) -> str:
    """Convert '10:00' -> '10:00 AM', '20:00' -> '8:00 PM'"""
    try:
        parts = time_str.strip().split(":")
        h = int(parts[0])
        m = int(parts[1]) if len(parts) > 1 else 0
        suffix = "PM" if h >= 12 else "AM"
        h12 = h if h <= 12 else h - 12
        if h12 == 0:
            h12 = 12
        return f"{h12}:{m:02d} {suffix}" if m != 0 else f"{h12}:00 {suffix}"
    except Exception:
        return time_str

def get_timings_file_path() -> str:
    if os.path.exists("/opt/zyphra"):
        return "/opt/zyphra/doctor_timings.json"
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "doctor_timings.json")

def get_doctor_timings(doctor_name: str = "Dr. Lakshmi Konduru") -> dict:
    """Retrieve active doctor timings from disk cache, falling back to database or defaults."""
    cache_path = get_timings_file_path()
    if os.path.exists(cache_path):
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                doc_map = data.get("doctors", {})
                doc_key = doctor_name.strip()
                if doc_key in doc_map:
                    return doc_map[doc_key]
                if data.get("from_time") and data.get("to_time"):
                    return data
        except Exception as e:
            print(f"[DOCTOR_TIMINGS] Error reading {cache_path}: {e}")

    # Fallback default
    from_time = "10:00"
    to_time = "18:00"
    from_12h = format_12h(from_time)
    to_12h = format_12h(to_time)
    return {
        "doctor_name": doctor_name,
        "from_time": from_time,
        "to_time": to_time,
        "from_12h": from_12h,
        "to_12h": to_12h,
        "start_h": 10,
        "start_m": 0,
        "end_h": 18,
        "end_m": 0,
        "label": f"{from_12h} - {to_12h}",
        "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat()
    }

def save_doctor_timings(
    from_time: str,
    to_time: str,
    doctor_name: str = "Dr. Lakshmi Konduru",
    user_id: Optional[str] = None,
    sb_client = None
) -> dict:
    """Save doctor timings to disk cache and synchronize with Supabase agents table."""
    from_time = from_time.strip()
    to_time = to_time.strip()
    doc_name = (doctor_name or "Dr. Lakshmi Konduru").strip()

    f_parts = from_time.split(":")
    t_parts = to_time.split(":")
    start_h = int(f_parts[0])
    start_m = int(f_parts[1]) if len(f_parts) > 1 else 0
    end_h = int(t_parts[0])
    end_m = int(t_parts[1]) if len(t_parts) > 1 else 0

    from_12h = format_12h(from_time)
    to_12h = format_12h(to_time)
    label = f"{from_12h} - {to_12h}"
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()

    timing_record = {
        "doctor_name": doc_name,
        "from_time": from_time,
        "to_time": to_time,
        "from_12h": from_12h,
        "to_12h": to_12h,
        "start_h": start_h,
        "start_m": start_m,
        "end_h": end_h,
        "end_m": end_m,
        "label": label,
        "updated_at": now_iso
    }

    # 1. Save to local disk cache
    cache_path = get_timings_file_path()
    try:
        existing_data = {}
        if os.path.exists(cache_path):
            try:
                with open(cache_path, "r", encoding="utf-8") as f:
                    existing_data = json.load(f)
            except Exception:
                existing_data = {}
        doctors = existing_data.get("doctors", {})
        doctors[doc_name] = timing_record
        existing_data.update(timing_record)
        existing_data["doctors"] = doctors

        os.makedirs(os.path.dirname(cache_path), exist_ok=True)
        with open(cache_path, "w", encoding="utf-8") as f:
            json.dump(existing_data, f, indent=2)
        print(f"[DOCTOR_TIMINGS] Saved to {cache_path}: {label}")
    except Exception as e:
        print(f"[DOCTOR_TIMINGS] Error writing disk cache {cache_path}: {e}")

    # 2. Synchronize to Supabase agents table
    if sb_client is None:
        try:
            from backend.supabase_client import supabase
            sb_client = supabase
        except Exception:
            sb_client = None

    if sb_client:
        try:
            query = sb_client.table("agents").select("id, name, metadata, system_prompt")
            if user_id:
                res = query.eq("user_id", str(user_id)).execute()
            else:
                res = query.execute()

            agents = res.data or []
            updated_count = 0
            for a in agents:
                a_name = a.get("name") or ""
                # Update if doctor name matches or agent belongs to Dr. Lakshmi Konduru
                if not doc_name or "Lakshmi" in doc_name and "Lakshmi" in a_name or doc_name in a_name:
                    meta = a.get("metadata") or {}
                    meta["opd_start_hour"] = start_h
                    meta["opd_start_min"] = start_m
                    meta["opd_end_hour"] = end_h
                    meta["opd_end_min"] = end_m
                    meta["opd_hours_label"] = label
                    meta["doctor_available_from"] = from_time
                    meta["doctor_available_to"] = to_time

                    prompt = a.get("system_prompt") or ""
                    # Replace variable or prior hours in prompt
                    for token in ("{doctor_timings}", "{available_timings}", "{opd_hours}", "{doctor_hours}"):
                        prompt = prompt.replace(token, label)
                    import re as _re
                    prompt = _re.sub(r'\{\{\s*(?:doctor_timings|available_timings|opd_hours|doctor_hours)\s*\}\}', label, prompt, flags=_re.IGNORECASE)

                    sb_client.table("agents").update({
                        "metadata": meta,
                        "system_prompt": prompt,
                        "updated_at": now_iso
                    }).eq("id", a["id"]).execute()
                    updated_count += 1
            print(f"[DOCTOR_TIMINGS] Updated {updated_count} agent(s) in Supabase with label {label}")
        except Exception as e:
            print(f"[DOCTOR_TIMINGS] Error syncing to Supabase agents: {e}")

    # 3. Invalidate Vobiz phone-to-agent cache if loaded in this process
    try:
        import vobiz_sdk_routes
        if hasattr(vobiz_sdk_routes, "_AGENT_BY_PHONE_CACHE"):
            vobiz_sdk_routes._AGENT_BY_PHONE_CACHE.clear()
            print("[DOCTOR_TIMINGS] Cleared _AGENT_BY_PHONE_CACHE")
    except Exception:
        pass

    return timing_record
