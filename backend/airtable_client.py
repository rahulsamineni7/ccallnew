import os
import requests
from requests.adapters import HTTPAdapter
import json
from typing import Optional, Dict, Any, List

_AIRTABLE_SESSION = requests.Session()
_at_adapter = HTTPAdapter(pool_connections=15, pool_maxsize=30)
_AIRTABLE_SESSION.mount('https://', _at_adapter)
_AIRTABLE_SESSION.mount('http://', _at_adapter)

_SCHEMA_CACHE: Dict[str, List[Dict[str, Any]]] = {}

class AirtableClient:
    """Client for integrating Airtable with voice agents (COD, Sales, Orders, Call Logs)."""

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key or os.environ.get("AIRTABLE_API_KEY", "")
        self.base_url = "https://api.airtable.com/v0"

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json"
        }

    def list_bases(self) -> List[Dict[str, Any]]:
        """Fetch all bases accessible with the given token."""
        url = f"{self.base_url}/meta/bases"
        try:
            r = _AIRTABLE_SESSION.get(url, headers=self._headers(), timeout=6)
            if r.status_code == 200:
                return r.json().get("bases", [])
            print(f"[AIRTABLE] list_bases returned status {r.status_code}: {r.text}")
            return []
        except Exception as e:
            print(f"[AIRTABLE] Error listing bases: {e}")
            return []

    def get_base_schema(self, base_id: str) -> List[Dict[str, Any]]:
        """Fetch tables and field definitions for a base with in-memory caching."""
        if base_id in _SCHEMA_CACHE:
            return _SCHEMA_CACHE[base_id]
        url = f"{self.base_url}/meta/bases/{base_id}/tables"
        try:
            r = _AIRTABLE_SESSION.get(url, headers=self._headers(), timeout=6)
            if r.status_code == 200:
                tables = r.json().get("tables", [])
                if tables:
                    _SCHEMA_CACHE[base_id] = tables
                return tables
            print(f"[AIRTABLE] get_base_schema returned status {r.status_code}: {r.text}")
            return []
        except Exception as e:
            print(f"[AIRTABLE] Error fetching schema for base {base_id}: {e}")
            return []

    def find_record_by_field(self, base_id: str, table_name: str, field_name: str, field_value: str) -> Optional[Dict[str, Any]]:
        """Find a record where field_name == field_value."""
        url = f"{self.base_url}/{base_id}/{table_name}"
        # Filter formula: {field_name} = 'field_value' or SEARCH('field_value', {field_name})
        formula = f"SEARCH('{field_value}', {{{field_name}}})"
        params = {"filterByFormula": formula, "maxRecords": 1}
        try:
            r = _AIRTABLE_SESSION.get(url, headers=self._headers(), params=params, timeout=6)
            if r.status_code == 200:
                records = r.json().get("records", [])
                if records:
                    return records[0]
            return None
        except Exception as e:
            print(f"[AIRTABLE] Error finding record in {table_name}: {e}")
            return None

    def _normalize_fields(self, base_id: str, table_name: str, fields: Dict[str, Any]) -> Dict[str, Any]:
        """Normalize field names and filter out fields not present in table schema."""
        # Common aliases mapping
        aliases = {
            "address": "Delivery Address",
            "delivery_address": "Delivery Address",
            "order status": "Status",
            "status": "Status",
            "name": "Customer Name",
            "customer_name": "Customer Name",
            "customer": "Customer Name",
            "phone": "Phone",
            "phone number": "Phone",
            "order id": "Order ID",
            "order_id": "Order ID",
            "notes": "Notes",
            "delivery_notes": "Notes",
            "reschedule date": "Reschedule Date",
            "reschedule_date": "Reschedule Date",
            "reschedule time": "Reschedule Time",
            "reschedule_time": "Reschedule Time",
            "cancellation reason": "Cancellation Reason",
            "cancellation_reason": "Cancellation Reason",
            "outcome": "Call Outcome",
            "call outcome": "Call Outcome",
            "call_outcome": "Call Outcome",
            "sentiment": "Sentiment",
            "summary": "Summary",
            "timestamp": "Timestamp",
            "flag reason": "Flag Reason",
            "flag_reason": "Flag Reason",
            "severity": "Severity"
        }

        # Try to get table fields
        schema_tables = self.get_base_schema(base_id)
        valid_fields = None
        for t in schema_tables:
            if t.get("name", "").lower() == table_name.lower():
                valid_fields = {f.get("name") for f in t.get("fields", [])}
                break

        normalized = {}
        for k, v in fields.items():
            if not v:
                continue
            # Try direct match
            target_key = k
            if valid_fields and target_key in valid_fields:
                normalized[target_key] = v
                continue

            # Try alias match
            clean_k = k.strip().lower()
            if clean_k in aliases:
                mapped_key = aliases[clean_k]
                if not valid_fields or mapped_key in valid_fields:
                    normalized[mapped_key] = v
                    continue

            # Case-insensitive match against valid fields
            if valid_fields:
                matched = False
                for vf in valid_fields:
                    if vf.lower() == clean_k:
                        normalized[vf] = v
                        matched = True
                        break
                if matched:
                    continue

            # If valid_fields could not be retrieved, keep normalized
            if valid_fields is None:
                normalized[target_key] = v

        return normalized

    def upsert_order(self, base_id: str, table_name: str, phone: str, fields: Dict[str, Any], order_id: Optional[str] = None) -> Dict[str, Any]:
        """Update existing record by phone or order_id, or create new record if none exists."""
        if not base_id or not self.api_key:
            return {"status": "skipped", "reason": "No Airtable base_id configured"}

        clean_fields = self._normalize_fields(base_id, table_name, fields)

        existing_record = None
        # Try matching by Order ID if provided
        if order_id:
            existing_record = self.find_record_by_field(base_id, table_name, "Order ID", order_id)

        # If not found by order_id, match by Phone
        if not existing_record and phone:
            # Clean phone (last 10 digits)
            clean_phone = phone.replace("+", "").replace("-", "").replace(" ", "")
            if len(clean_phone) >= 10:
                clean_phone = clean_phone[-10:]
            existing_record = self.find_record_by_field(base_id, table_name, "Phone", clean_phone)

        # Update existing
        if existing_record:
            rec_id = existing_record["id"]
            url = f"{self.base_url}/{base_id}/{table_name}/{rec_id}"
            payload = {"fields": clean_fields}
            try:
                r = _AIRTABLE_SESSION.patch(url, headers=self._headers(), json=payload, timeout=6)
                if r.status_code in (200, 201):
                    print(f"[AIRTABLE] [OK] Updated record {rec_id} in {table_name}")
                    return {"status": "success", "action": "updated", "record_id": rec_id, "data": r.json()}
                else:
                    print(f"[AIRTABLE] [FAIL] Failed to update {rec_id}: {r.status_code} {r.text}")
                    return {"status": "error", "message": r.text}
            except Exception as e:
                print(f"[AIRTABLE] Error updating record: {e}")
                return {"status": "error", "message": str(e)}

        # Create new record
        url = f"{self.base_url}/{base_id}/{table_name}"
        if phone and "Phone" not in clean_fields:
            clean_fields["Phone"] = phone
        if order_id and "Order ID" not in clean_fields:
            clean_fields["Order ID"] = order_id

        payload = {"fields": clean_fields}
        try:
            r = _AIRTABLE_SESSION.post(url, headers=self._headers(), json=payload, timeout=6)
            if r.status_code in (200, 201):
                rec = r.json()
                print(f"[AIRTABLE] [OK] Created new record {rec.get('id')} in {table_name}")
                return {"status": "success", "action": "created", "record_id": rec.get("id"), "data": rec}
            else:
                print(f"[AIRTABLE] [FAIL] Failed to create record: {r.status_code} {r.text}")
                return {"status": "error", "message": r.text}
        except Exception as e:
            print(f"[AIRTABLE] Error creating record: {e}")
            return {"status": "error", "message": str(e)}

    def log_call(self, base_id: str, table_name: str, payload_fields: Dict[str, Any]) -> Dict[str, Any]:
        """Insert a log record in Call Logs table."""
        if not base_id or not self.api_key:
            return {"status": "skipped"}
        clean_fields = self._normalize_fields(base_id, table_name, payload_fields)
        url = f"{self.base_url}/{base_id}/{table_name}"
        try:
            r = _AIRTABLE_SESSION.post(url, headers=self._headers(), json={"fields": clean_fields}, timeout=6)
            return {"status": "success" if r.status_code in (200, 201) else "error"}
        except Exception as e:
            print(f"[AIRTABLE] Error logging call: {e}")
            return {"status": "error", "message": str(e)}

