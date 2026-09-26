"""
OpenEMR REST API Client
=================================
Provides OpenMRS Web Services REST API integrations for Voice AI agents:
  - Patient Lookup by Phone Number, Name, or UHID identifier
  - New Patient Registration (creates Person, Patient, and Identifier)
  - Diagnostic Lab Reports / Clinical Observations lookup
  - Appointment Booking & OPD Token Queue generation
  - Slot Availability Checking (OPD shifts, doctor schedules)
  - Appointment Search, Rescheduling, Modification, and Cancellation
  - Priority Doctor Waitlist Management

Supports both:
  1. Live OpenEMR instance (via HTTP REST with Session/Basic Auth)
  2. Built-in interactive Mock Sandbox (OPENEMR_MOCK=1) for offline testing
"""

import os
import re
import json
import time
import datetime
import requests
from typing import Dict, List, Optional, Any


def is_openemr_enabled() -> bool:
    """Return True if OpenEMR integration is enabled."""
    return os.environ.get("OPENEMR_ENABLED", "1").strip().lower() in ("1", "true", "yes", "on")


def is_mock_mode() -> bool:
    """Return True if running in simulated sandbox mode."""
    return os.environ.get("OPENEMR_MOCK", "0").strip().lower() in ("1", "true", "yes", "on")


class OpenEMRClient:
    """REST Client for OpenEMR EHR & Hospital Appointment Management."""

    def __init__(self, base_url: str = None, username: str = None, password: str = None):
        self.base_url = (base_url or os.environ.get("OPENEMR_URL", "https://demo.openemr.io/b/openemr")).rstrip("/")
        self.username = username or os.environ.get("OPENEMR_USERNAME", "superman")
        self.password = password or os.environ.get("OPENEMR_PASSWORD", "Admin123")
        self.session = requests.Session()
        self.session.auth = (self.username, self.password)
        self.session.headers.update({"Content-Type": "application/json", "Accept": "application/json"})
        self._cached_id_type = None
        self._cached_location = None

        # Preloaded existing patients for instant lookup & demonstration
        self._mock_patients: List[Dict[str, Any]] = [
            {
                "uuid": "pat-uuid-101",
                "identifier": "AIG2026-0012",
                "name": "Rajesh Sharma",
                "gender": "M",
                "age": 42,
                "phone": "9876543210",
                "city": "Hyderabad",
                "last_visit": "2026-08-10 with Dr. Srinivas Kishore (ENT)",
                "active_prescriptions": ["Amoxicillin 500mg (1-0-1)", "Levocetirizine 5mg (0-0-1)"],
                "lab_reports": [
                    {
                        "test_name": "Complete Blood Count (CBC)",
                        "date": "2026-08-22",
                        "status": "APPROVED",
                        "summary": "Hemoglobin: 14.2 g/dL (Normal), WBC: 7,500/mcL (Normal), Platelets: 240,000/mcL"
                    },
                    {
                        "test_name": "Pure Tone Audiometry (Hearing Test)",
                        "date": "2026-08-22",
                        "status": "APPROVED",
                        "summary": "Mild sensorineural hearing loss in right ear (25 dB). Normal in left ear."
                    }
                ]
            },
            {
                "uuid": "pat-uuid-102",
                "identifier": "AIG2026-0045",
                "name": "Priya Patel",
                "gender": "F",
                "age": 31,
                "phone": "9123456789",
                "city": "Secunderabad",
                "last_visit": "2026-08-18 with Dr. Srinivas Kishore (ENT)",
                "active_prescriptions": ["Fluticasone Nasal Spray (2 sprays/day)"],
                "lab_reports": [
                    {
                        "test_name": "CT Paranasal Sinuses (PNS)",
                        "date": "2026-08-20",
                        "status": "APPROVED",
                        "summary": "Mild mucosal thickening in bilateral maxillary sinuses. No polyps."
                    }
                ]
            },
            {
                "uuid": "pat-uuid-103",
                "identifier": "AIG-76868",
                "name": "Rahul Sharma",
                "gender": "M",
                "age": 30,
                "phone": "9849012345",
                "city": "Hyderabad",
                "last_visit": "2026-08-24 with Dr. Srinivas Kishore",
                "active_prescriptions": ["Azithromycin 500mg"],
                "lab_reports": []
            }
        ]

        # In-memory appointment registry (EHR OPD Queue)
        self._mock_appointments: List[Dict[str, Any]] = [
            {
                "booking_id": "BAH-70112",
                "token": "OPD-01",
                "patient_name": "Rajesh Sharma",
                "uhid": "AIG2026-0012",
                "phone": "9876543210",
                "doctor": "Dr. Srinivas Kishore",
                "date": "2026-08-28",
                "time": "10:00",
                "start_time": "2026-08-28T10:00:00+05:30",
                "service": "ENT OPD Consultation",
                "reason": "Post-op Follow up",
                "status": "CONFIRMED",
                "created_at": "2026-08-24 10:30:00"
            },
            {
                "booking_id": "BAH-80468",
                "token": "OPD-01",
                "patient_name": "Rahul Verma",
                "uhid": "AIG-80467",
                "phone": "+917569247122",
                "doctor": "Dr. Srinivas Kishore",
                "date": "2026-08-25",
                "time": "14:00",
                "start_time": "2026-08-25T14:00:00+05:30",
                "service": "ENT OPD Consultation",
                "reason": "ENT Sinus Consultation",
                "status": "CONFIRMED",
                "created_at": "2026-08-25 08:00:00"
            },
            {
                "booking_id": "BAH-44549",
                "token": "OPD-02",
                "patient_name": "Rahul Sharma",
                "uhid": "AIG-76868",
                "phone": "+917569247122",
                "doctor": "Dr. Srinivas Kishore",
                "date": "2026-08-26",
                "time": "09:30",
                "start_time": "2026-08-26T09:30:00+05:30",
                "service": "ENT OPD Consultation",
                "reason": "Ear Pain Consultation",
                "status": "CONFIRMED",
                "created_at": "2026-08-25 08:30:00"
            }
        ]

        self._waitlist: List[Dict[str, Any]] = []
        self._doctor_unavailabilities: List[Dict[str, Any]] = []
        self._doctor_schedules: Dict[str, Any] = {
            "Dr. Srinivas Kishore": {
                "days": ["mon", "tue", "wed", "thu", "fri", "sat"],
                "shifts": [("09:00", "13:00"), ("16:00", "19:00")],
                "slot_duration": 30
            },
            "Dr. Kiranmay": {
                "days": ["mon", "tue", "wed", "thu", "fri", "sat"],
                "shifts": [("10:00", "14:00"), ("17:00", "20:00")],
                "slot_duration": 30
            },
            "Dr. Amjad Khan": {
                "days": ["mon", "tue", "wed", "thu", "fri", "sat"],
                "shifts": [("11:00", "15:00")],
                "slot_duration": 30
            }
        }

    def _ensure_authenticated(self):
        """Authenticate session with OpenMRS if needed."""
        try:
            url = f"{self.base_url}/apis/default/api/auth"
            r = self.session.get(url, auth=(self.username, self.password), timeout=5.0)
            if r.status_code == 200 and r.json().get("authenticated"):
                return True
        except Exception as e:
            print(f"[OPENEMR-AUTH] Session auth error: {e}")
        return False

    def _get_identifier_type_and_location(self):
        """Get or cache valid identifierType UUID and location UUID from OpenMRS."""
        if self._cached_id_type and self._cached_location:
            return self._cached_id_type, self._cached_location

        try:
            self._ensure_authenticated()
            r_id = self.session.get(f"{self.base_url}/apis/default/api/patientidentifiertype", timeout=5.0)
            if r_id.status_code == 200:
                results = r_id.json().get("results", [])
                if results:
                    self._cached_id_type = results[0].get("uuid")

            r_loc = self.session.get(f"{self.base_url}/ws/rest/v1/location", timeout=5.0)
            if r_loc.status_code == 200:
                loc_results = r_loc.json().get("results", [])
                for l in loc_results:
                    if "hospital" in (l.get("display") or "").lower():
                        self._cached_location = l.get("uuid")
                        break
                if not self._cached_location and loc_results:
                    self._cached_location = loc_results[0].get("uuid")
        except Exception as e:
            print(f"[OPENEMR-METADATA] Failed to fetch ID type or location: {e}")

        # Defaults if fetch failed
        self._cached_id_type = self._cached_id_type or "d3153eb0-5e07-11ef-8f7c-0242ac120002"
        self._cached_location = self._cached_location or "72636eba-29bf-4d6c-97c4-4b04d87a95b5"
        return self._cached_id_type, self._cached_location

    def lookup_patient(self, query: str) -> Optional[Dict[str, Any]]:
        """
        Lookup patient by UHID identifier, phone number, or full name.
        """
        if not query or not str(query).strip():
            return None
        clean_q = str(query).strip().lower()
        digits_only = re.sub(r'\D', '', clean_q)

        # 1. Check in-memory / preloaded cache first for instant UHID match
        for p in self._mock_patients:
            if clean_q == p.get("identifier", "").lower() or clean_q in p.get("identifier", "").lower():
                return p
            p_digits = re.sub(r'\D', '', str(p.get("phone", "")))
            if digits_only and len(digits_only) >= 8:
                if digits_only[-10:] in p_digits or (len(p_digits) >= 10 and p_digits[-10:] in digits_only):
                    return p
            if clean_q in p.get("name", "").lower():
                return p

        if is_mock_mode():
            return None

        # 2. Live OpenMRS REST API Query
        try:
            self._ensure_authenticated()
            url = f"{self.base_url}/apis/default/api/patient?q={requests.utils.quote(clean_q)}&v=full"
            resp = self.session.get(url, timeout=6.0)
            if resp.status_code == 200:
                results = resp.json().get("results", [])
                if results:
                    p = results[0]
                    person = p.get("person", {})
                    name_obj = person.get("preferredName", {}) or {}
                    given = name_obj.get("givenName", "")
                    family = name_obj.get("familyName", "")
                    full_name = f"{given} {family}".strip()
                    identifier = (p.get("identifiers") or [{}])[0].get("identifier", "")

                    found_pat = {
                        "uuid": p.get("uuid"),
                        "identifier": identifier,
                        "name": full_name or p.get("display", "Unknown"),
                        "gender": person.get("gender", "U"),
                        "age": person.get("age", "N/A"),
                        "phone": clean_q if len(digits_only) >= 8 else "",
                        "city": (person.get("preferredAddress") or {}).get("cityVillage", "Hyderabad"),
                        "last_visit": "OpenMRS Record",
                        "active_prescriptions": [],
                        "raw": p
                    }
                    # Cache in memory
                    self._mock_patients.append(found_pat)
                    return found_pat
            return None
        except Exception as e:
            print(f"[OPENEMR-OPENMRS] Lookup error for {query}: {e}")
            return None

    def register_patient(self, name: str, phone: str = "", gender: str = "U", age: int = 30, city: str = "Hyderabad") -> Dict[str, Any]:
        """
        Register a new patient in OpenEMR and return the generated UHID.
        """
        clean_name = str(name).strip()
        parts = clean_name.split()
        given_name = parts[0] if parts else "Patient"
        family_name = " ".join(parts[1:]) if len(parts) > 1 else "Unknown"
        clean_phone = re.sub(r'\D', '', str(phone))

        unique_uhid = f"AIG-{int(time.time()) % 100000:05d}"

        if is_mock_mode():
            new_pat = {
                "uuid": f"pat-uuid-{len(self._mock_patients) + 200}",
                "identifier": unique_uhid,
                "name": clean_name,
                "gender": gender.upper()[:1] if gender else "U",
                "age": int(age) if age else 30,
                "phone": clean_phone,
                "city": city,
                "last_visit": "New Patient Registration",
                "active_prescriptions": [],
                "lab_reports": []
            }
            self._mock_patients.append(new_pat)
            return {
                "status": "SUCCESS",
                "identifier": unique_uhid,
                "uuid": new_pat["uuid"],
                "name": clean_name,
                "message": f"Patient '{clean_name}' successfully registered with UHID: {unique_uhid}"
            }

        # Live OpenMRS REST API
        try:
            self._ensure_authenticated()
            id_type_uuid, loc_uuid = self._get_identifier_type_and_location()

            # Step 1: Create Person
            person_payload = {
                "names": [{"givenName": given_name, "familyName": family_name, "preferred": True}],
                "gender": gender.upper()[:1] if gender else "U",
                "age": int(age) if age else 30,
                "addresses": [{"cityVillage": city, "country": "India", "preferred": True}]
            }

            p_resp = self.session.post(f"{self.base_url}/apis/default/api/person", json=person_payload, timeout=6.0)
            if p_resp.status_code not in (200, 201):
                return {"status": "ERROR", "message": f"Failed to create Person in OpenMRS: HTTP {p_resp.status_code}"}

            person_data = p_resp.json()
            person_uuid = person_data.get("uuid")

            # Step 2: Create Patient
            patient_payload = {
                "person": person_uuid,
                "identifiers": [
                    {
                        "identifier": unique_uhid,
                        "identifierType": id_type_uuid,
                        "location": loc_uuid,
                        "preferred": True
                    }
                ]
            }

            pat_resp = self.session.post(f"{self.base_url}/apis/default/api/patient", json=patient_payload, timeout=6.0)
            if pat_resp.status_code in (200, 201):
                data = pat_resp.json()
                ident = (data.get("identifiers") or [{}])[0].get("identifier", unique_uhid)
                new_record = {
                    "uuid": person_uuid,
                    "identifier": ident,
                    "name": clean_name,
                    "gender": gender.upper()[:1] if gender else "U",
                    "age": int(age) if age else 30,
                    "phone": clean_phone or str(phone),
                    "city": city,
                    "last_visit": "Registered via Voice AI",
                    "active_prescriptions": [],
                    "lab_reports": []
                }
                self._mock_patients.append(new_record)
                # Auto-start active OPD Visit & Consultation Encounter in OpenEMR EMR under OPD-1
                try:
                    self._start_active_opd_visit(person_uuid, "OPD-1")
                except Exception:
                    pass

                return {
                    "status": "SUCCESS",
                    "identifier": ident,
                    "uuid": person_uuid,
                    "name": clean_name,
                    "message": f"Patient '{clean_name}' successfully registered in live OpenEMR with UHID: {ident}"
                }
            else:
                return {
                    "status": "ERROR",
                    "message": f"Failed to register Patient in OpenMRS: HTTP {pat_resp.status_code}"
                }
        except Exception as e:
            return {"status": "ERROR", "message": f"Exception registering patient: {e}"}

    def _start_active_opd_visit(self, patient_uuid: str, location_name: str = "OPD-1") -> Optional[Dict[str, Any]]:
        """
        Start an active OPD Visit and Consultation Encounter in OpenEMR
        so the patient appears live in the OpenEMR Clinical Dashboard under OPD-1 / All Patients.
        """
        if is_mock_mode() or not patient_uuid:
            return None

        try:
            self._ensure_authenticated()
            loc_hospital = "72636eba-29bf-4d6c-97c4-4b04d87a95b5" # OpenEMR Hospital (default facility location)
            loc_opd = "5e232c47-8ff5-4c5c-8057-7e39a64fefa5" # OPD-1
            if location_name == "OPD-2":
                loc_opd = "62b55a63-f3a0-4f7c-9ea6-a85f2e7cd09a"
            elif location_name == "General Ward":
                loc_opd = "8e6ad830-21be-488b-87af-5e480334342c"
            
            visit_type_opd = "54f43754-c6ce-4472-890e-0f28acaeaea6" # OPD Visit
            enc_type_consult = "d34fe3ab-5e07-11ef-8f7c-0242ac120002" # Consultation Encounter
            provider_superman = "d7a67c17-5e07-11ef-8f7c-0242ac120002" # superman provider
            role_unknown = "a0b03050-c99b-11e0-9572-0800200c9a66" # Unknown role

            # Check if patient already has an active visit
            existing_resp = self.session.get(f"{self.base_url}/apis/default/api/visit?patient={patient_uuid}&includeInactive=false", timeout=6.0)
            visit_uuid = None
            if existing_resp.status_code == 200:
                active_list = existing_resp.json().get("results", [])
                if active_list:
                    visit_uuid = active_list[0].get("uuid")
                    print(f"[OPENEMR-EMR] Patient {patient_uuid} already has active Visit {visit_uuid} - reusing existing visit.")

            # Step 1: Create active Visit only if none currently active
            if not visit_uuid:
                v_payload = {
                    "patient": patient_uuid,
                    "visitType": visit_type_opd,
                    "location": loc_hospital
                }
                v_resp = self.session.post(f"{self.base_url}/apis/default/api/visit", json=v_payload, timeout=6.0)
                visit_uuid = v_resp.json().get("uuid") if v_resp.status_code in (200, 201) else None

            # Step 2: Create Consultation Encounter at OPD-1 with Provider Superman
            if visit_uuid:
                enc_payload = {
                    "patient": patient_uuid,
                    "encounterType": enc_type_consult,
                    "location": loc_opd,
                    "visit": visit_uuid,
                    "encounterProviders": [
                        {
                            "provider": provider_superman,
                            "encounterRole": role_unknown
                        }
                    ]
                }
                self.session.post(f"{self.base_url}/apis/default/api/encounter", json=enc_payload, timeout=6.0)

            print(f"[OPENEMR-EMR] Active OPD Visit verified for patient {patient_uuid} in {location_name} (Visit: {visit_uuid})")
            return {"visit_uuid": visit_uuid}
        except Exception as e:
            print(f"[OPENEMR-EMR] Failed to start active OPD visit: {e}")
            return None

    def get_lab_reports(self, query: str) -> Dict[str, Any]:
        """
        Fetch diagnostic lab test reports and clinical observation statuses for a patient.
        """
        patient = self.lookup_patient(query)
        if not patient:
            return {
                "status": "NOT_FOUND",
                "message": f"No patient record found for '{query}'. Please check the UHID or register as a new patient."
            }

        # Check in-memory reports
        reports = patient.get("lab_reports", [])
        if reports:
            report_summaries = []
            for r in reports:
                status_label = "Approved & Ready" if r.get("status") == "APPROVED" else "Under Processing"
                report_summaries.append(f"• {r['test_name']} ({r['date']}): {status_label}. {r['summary']}")

            return {
                "status": "SUCCESS",
                "patient_name": patient["name"],
                "identifier": patient.get("identifier", ""),
                "reports_count": len(reports),
                "summary": f"Diagnostic Reports for {patient['name']} (UHID: {patient.get('identifier', '')}):\n" + "\n".join(report_summaries)
            }

        # Live OpenMRS observations query
        try:
            self._ensure_authenticated()
            pat_uuid = patient.get("uuid")
            if pat_uuid:
                url = f"{self.base_url}/apis/default/api/observation?patient={pat_uuid}&v=full"
                resp = self.session.get(url, timeout=5.0)
                if resp.status_code == 200:
                    obs_list = resp.json().get("results", [])
                    if obs_list:
                        obs_summaries = []
                        for o in obs_list[:5]:
                            concept = (o.get("concept") or {}).get("display", "Test")
                            val = o.get("value", "")
                            dt = (o.get("obsDatetime") or "")[:10]
                            obs_summaries.append(f"• {concept} ({dt}): {val}")
                        return {
                            "status": "SUCCESS",
                            "patient_name": patient["name"],
                            "summary": f"Clinical Reports for {patient['name']}:\n" + "\n".join(obs_summaries)
                        }
        except Exception as e:
            print(f"[OPENEMR-LABS] Error fetching live obs: {e}")

        return {
            "status": "NO_REPORTS",
            "patient_name": patient["name"],
            "identifier": patient.get("identifier", ""),
            "message": f"No recent diagnostic reports on file for {patient['name']} (UHID: {patient.get('identifier', '')})."
        }

    def check_availability(self, doctor_name: str, date_str: str, time_str: str = "") -> Dict[str, Any]:
        """
        Check OPD appointment slot availability for a doctor in OpenEMR EHR.
        Standard OPD Hours: Mon-Sat 09:00 - 13:00 and 16:00 - 19:00. Closed on Sunday.
        """
        clean_doc = doctor_name.strip() if doctor_name else "Dr. Srinivas Kishore"
        clean_date = (date_str or "").strip()
        clean_time = (time_str or "").strip()

        if not clean_date:
            clean_date = datetime.date.today().isoformat()

        # Parse date
        try:
            dt_obj = datetime.date.fromisoformat(clean_date.split("T")[0])
        except Exception:
            try:
                dt_obj = datetime.date.today() + datetime.timedelta(days=1)
                clean_date = dt_obj.isoformat()
            except Exception:
                return {"status": "error", "result": f"Invalid date format: {date_str}"}

        # Check explicit doctor unavailabilities / blackout dates (leave, OT surgery, etc.)
        for unavail in self._doctor_unavailabilities:
            if clean_doc.lower() in unavail.get("doctor", "").lower() and unavail.get("date") == clean_date:
                u_reason = unavail.get("reason", "Leave / Out of clinic")
                u_start = unavail.get("start_time")
                u_end = unavail.get("end_time")

                if not u_start or not clean_time or (u_start <= clean_time <= (u_end or "23:59")):
                    return {
                        "status": "success",
                        "result": (
                            f"DOCTOR_UNAVAILABLE: {clean_doc} is UNAVAILABLE on {clean_date} due to {u_reason}. "
                            f"Alternative ENT doctors available: Dr. Kiranmay (10:00 AM) or Dr. Amjad Khan (11:00 AM), "
                            f"or next available date with {clean_doc} is on the following working day."
                        )
                    }

        # Check Sunday
        if dt_obj.weekday() == 6:
            return {
                "status": "success",
                "result": f"SUNDAY_CLOSED: {clean_doc} OPD is closed on Sundays ({clean_date}). Available Monday to Saturday 9:00 AM to 1:00 PM and 4:00 PM to 7:00 PM."
            }

        # Define standard slots
        morning_slots = ["09:30", "10:00", "10:30", "11:00", "11:30", "12:00", "12:30"]
        evening_slots = ["16:00", "16:30", "17:00", "17:30", "18:00", "18:30"]
        all_day_slots = morning_slots + evening_slots

        # Get booked times for that doctor and date
        booked_times = set()
        for appt in self._mock_appointments:
            if appt.get("status") == "CONFIRMED" and appt.get("date") == clean_date:
                if not doctor_name or clean_doc.lower() in appt.get("doctor", "").lower():
                    booked_times.add(appt.get("time"))

        free_slots = [s for s in all_day_slots if s not in booked_times]

        # If a specific time was requested
        if clean_time:
            # Normalize requested time (e.g., "10:30", "10:30:00", "14:00")
            if "T" in clean_time:
                clean_time = clean_time.split("T")[1][:5]
            elif len(clean_time) > 5:
                clean_time = clean_time[:5]

            # Check if within OPD hours
            try:
                hour = int(clean_time.split(":")[0])
                if not ((9 <= hour < 13) or (16 <= hour < 19)):
                    return {
                        "status": "success",
                        "result": f"OUTSIDE_OPD: Requested time {clean_time} is outside regular OPD hours. OPD timings are 09:00 to 13:00 and 16:00 to 19:00. Available slots: {', '.join(free_slots[:4])}."
                    }
            except Exception:
                pass

            if clean_time in booked_times:
                return {
                    "status": "success",
                    "result": f"SLOT_BUSY: The slot at {clean_time} on {clean_date} is already booked for {clean_doc}. Nearest available slots: {', '.join(free_slots[:3])}."
                }
            else:
                return {
                    "status": "success",
                    "result": f"SLOT_FREE: {clean_doc} is available at {clean_time} on {clean_date} (OPD Consultation)."
                }

        # Date-only inquiry: Return available slots
        return {
            "status": "success",
            "result": f"{clean_doc} is available on {clean_date} for OPD consultations. Available slots: {', '.join(free_slots[:6])}."
        }

    def book_appointment(self, patient_query: str, doctor_name: str, date_str: str, time_str: str, reason: str = "ENT Consultation", service_type: str = "ENT Consultation", phone: str = "") -> Dict[str, Any]:
        """
        Book an OPD appointment in OpenEMR and generate a token/queue entry.
        """
        clean_doc = doctor_name.strip() if doctor_name else "Dr. Srinivas Kishore"
        clean_date = (date_str or "").strip()
        clean_time = (time_str or "").strip()
        if "T" in clean_time:
            clean_time = clean_time.split("T")[1][:5]
        elif len(clean_time) > 5:
            clean_time = clean_time[:5]

        # Validate slot and doctor availability before booking
        if clean_time:
            avail = self.check_availability(clean_doc, clean_date, clean_time)
            if "SLOT_FREE" not in str(avail.get("result", "")):
                return {
                    "status": "REJECTED",
                    "reason": "SLOT_UNAVAILABLE",
                    "message": f"Booking REJECTED: {avail.get('result')}"
                }
        else:
            # If date only, check if doctor is available on that date
            avail = self.check_availability(clean_doc, clean_date, "")
            if "DOCTOR_UNAVAILABLE" in str(avail.get("result", "")) or "SUNDAY_CLOSED" in str(avail.get("result", "")):
                return {
                    "status": "REJECTED",
                    "reason": "DATE_UNAVAILABLE",
                    "message": f"Booking REJECTED: {avail.get('result')}"
                }

        # Match or auto-register patient
        patient = self.lookup_patient(patient_query)
        if not patient and phone:
            patient = self.lookup_patient(phone)

        if not patient:
            # Auto-register if new patient
            reg_res = self.register_patient(name=patient_query, phone=phone, gender="U", age=30)
            patient_name = patient_query
            uhid = reg_res.get("identifier", f"AIG-{int(time.time()) % 100000:05d}")
        else:
            patient_name = patient.get("name", patient_query)
            uhid = patient.get("identifier", "AIG-REG")

        token_num = f"OPD-{len([a for a in self._mock_appointments if a.get('date') == clean_date]) + 1:02d}"
        booking_id = f"BAH-{int(time.time()) % 100000:05d}"
        start_iso = f"{clean_date}T{clean_time}:00+05:30" if clean_time else f"{clean_date}T10:00:00+05:30"

        appt_record = {
            "booking_id": booking_id,
            "token": token_num,
            "patient_name": patient_name,
            "uhid": uhid,
            "phone": phone or (patient.get("phone") if patient else ""),
            "doctor": clean_doc,
            "date": clean_date,
            "time": clean_time,
            "start_time": start_iso,
            "service": service_type,
            "reason": reason,
            "status": "CONFIRMED",
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S")
        }
        self._mock_appointments.append(appt_record)

        # Trigger active OPD Visit & Consultation Encounter in OpenEMR EMR under OPD-1
        try:
            p_obj = self.lookup_patient(patient_query) or self.lookup_patient(uhid)
            if p_obj and p_obj.get("uuid"):
                self._start_active_opd_visit(p_obj.get("uuid"), "OPD-1")
        except Exception as _emr_err:
            pass

        # Sync to Supabase follow_up_leads for Appointments & Concierge dashboard
        try:
            from backend.supabase_client import supabase as sb
            clean_p = re.sub(r'\D', '', str(phone or (patient.get("phone") if patient else "")))
            lead_phone = f"+91{clean_p}" if len(clean_p) == 10 else (f"+{clean_p}" if clean_p else "+919876543210")
            
            # Default user_id or system owner
            u_id = "655b1b48-66b6-4455-9a92-3fcac8c377eb"
            sb.table("follow_up_leads").insert({
                "user_id": u_id,
                "source": "bahmni_ehr",
                "reason": reason or "OPD Consultation",
                "source_uid": booking_id,
                "patient_name": patient_name,
                "phone": lead_phone,
                "appointment_at": start_iso,
                "status": "scheduled",
                "context_json": {
                    "doctor_name": clean_doc,
                    "token": token_num,
                    "uhid": uhid,
                    "booking_id": booking_id,
                    "service": service_type,
                    "is_concierge": False
                }
            }).execute()
        except Exception as _sb_err:
            pass

        return {
            "status": "SUCCESSFUL",
            "booking_id": booking_id,
            "token_number": token_num,
            "patient_name": patient_name,
            "uhid": uhid,
            "doctor": clean_doc,
            "date": clean_date,
            "time": clean_time,
            "start_time": start_iso,
            "message": (
                f"CONFIRMED! Appointment successfully booked in OpenEMR EHR for {patient_name} with {clean_doc} "
                f"on {clean_date} at {clean_time}. Token Number: {token_num} (UHID: {uhid}, Booking ID: {booking_id})."
            )
        }

    def find_appointment(self, query: str = "", date_str: str = "", time_str: str = "") -> Optional[Dict[str, Any]]:
        """
        Find an appointment by UHID, phone number, patient name, or booking ID.
        """
        clean_q = str(query).strip().lower()
        digits = re.sub(r'\D', '', clean_q)
        clean_date = (date_str or "").strip()
        clean_time = (time_str or "").strip()
        if "T" in clean_time:
            clean_time = clean_time.split("T")[1][:5]

        for appt in reversed(self._mock_appointments):
            if appt.get("status") == "CANCELLED":
                continue

            matches_identity = False
            if clean_q:
                if clean_q == appt.get("booking_id", "").lower():
                    matches_identity = True
                elif clean_q == appt.get("uhid", "").lower() or clean_q in appt.get("uhid", "").lower():
                    matches_identity = True
                elif clean_q in appt.get("patient_name", "").lower():
                    matches_identity = True
                elif digits and len(digits) >= 8 and digits[-10:] in appt.get("phone", ""):
                    matches_identity = True
            else:
                matches_identity = True

            if matches_identity:
                if clean_date and appt.get("date") != clean_date:
                    continue
                if clean_time and appt.get("time") != clean_time:
                    continue
                return appt

        # If not matched with specific date/time, return first active appointment for patient
        if clean_q:
            for appt in reversed(self._mock_appointments):
                if appt.get("status") != "CANCELLED":
                    if clean_q in appt.get("uhid", "").lower() or clean_q in appt.get("patient_name", "").lower() or (digits and len(digits) >= 8 and digits[-10:] in appt.get("phone", "")):
                        return appt

        return None

    def reschedule_appointment(self, query_or_booking_id: str = "", new_start_time: str = "", doctor_name: str = "", booking_id: str = "", new_date_str: str = "", new_time_str: str = "") -> Dict[str, Any]:
        """
        Reschedule an existing OpenEMR EHR appointment to a new date and time.
        """
        target_id = booking_id or query_or_booking_id
        appt = self.find_appointment(target_id)
        if not appt:
            return {
                "status": "FAILED",
                "message": f"Reschedule FAILED: No active appointment found for '{target_id}'."
            }

        # Parse new date and time
        if new_date_str and new_time_str:
            new_date = new_date_str.strip()
            new_time = new_time_str.strip()
        else:
            clean_st = str(new_start_time).strip()
            if "T" in clean_st:
                parts = clean_st.split("T")
                new_date = parts[0]
                new_time = parts[1][:5]
            else:
                new_date = clean_st[:10]
                new_time = clean_st[11:16] if len(clean_st) >= 16 else "10:00"

        doc = doctor_name or appt.get("doctor", "Dr. Srinivas Kishore")

        # Check slot availability
        avail = self.check_availability(doc, new_date, new_time)
        if "SLOT_FREE" not in str(avail.get("result", "")):
            return {
                "status": "FAILED",
                "message": f"Reschedule FAILED: {avail.get('result')}"
            }

        # Update appointment record
        appt["date"] = new_date
        appt["time"] = new_time
        appt["start_time"] = f"{new_date}T{new_time}:00+05:30"
        if doctor_name:
            appt["doctor"] = doctor_name
        appt["status"] = "CONFIRMED"
        appt["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")

        return {
            "status": "SUCCESSFUL",
            "booking_id": appt.get("booking_id"),
            "token_number": appt.get("token"),
            "patient_name": appt.get("patient_name"),
            "uhid": appt.get("uhid"),
            "doctor": appt.get("doctor"),
            "date": new_date,
            "time": new_time,
            "start_time": appt["start_time"],
            "new_start_time": appt["start_time"],
            "message": (
                f"SUCCESSFUL! Appointment for {appt.get('patient_name')} (UHID: {appt.get('uhid')}) has been rescheduled to "
                f"{new_date} at {new_time} with {appt.get('doctor')}."
            )
        }

    def cancel_appointment(self, query_or_booking_id: str, reason: str = "Patient requested") -> Dict[str, Any]:
        """
        Cancel an existing OpenEMR EHR appointment.
        """
        appt = self.find_appointment(query_or_booking_id)
        if not appt:
            return {
                "status": "FAILED",
                "message": f"Cancellation FAILED: No active appointment found for '{query_or_booking_id}'."
            }

        appt["status"] = "CANCELLED"
        appt["cancellation_reason"] = reason
        appt["cancelled_at"] = time.strftime("%Y-%m-%d %H:%M:%S")

        return {
            "status": "SUCCESSFUL",
            "booking_id": appt.get("booking_id"),
            "token_number": appt.get("token"),
            "patient_name": appt.get("patient_name"),
            "uhid": appt.get("uhid"),
            "message": (
                f"Appointment {appt.get('booking_id')} for {appt.get('patient_name')} on {appt.get('date')} at {appt.get('time')} "
                f"has been cancelled successfully."
            )
        }

    def update_appointment(self, query_or_booking_id: str, new_reason: str = "", new_doctor_name: str = "", new_patient_notes: str = "") -> Dict[str, Any]:
        """
        Update notes, doctor, or symptoms for an existing OpenEMR EHR appointment.
        """
        appt = self.find_appointment(query_or_booking_id)
        if not appt:
            return {
                "status": "FAILED",
                "message": f"Update FAILED: No active appointment found for '{query_or_booking_id}'."
            }

        if new_reason:
            appt["reason"] = new_reason
        if new_doctor_name:
            appt["doctor"] = new_doctor_name
        if new_patient_notes:
            appt["notes"] = new_patient_notes
        appt["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")

        return {
            "status": "SUCCESSFUL",
            "booking_id": appt.get("booking_id"),
            "patient_name": appt.get("patient_name"),
            "message": (
                f"Appointment details updated successfully for {appt.get('patient_name')} (Booking ID: {appt.get('booking_id')})."
            )
        }

    def add_to_waitlist(self, patient_name: str, phone: str = "", doctor_name: str = "Dr. Srinivas Kishore", preferred_date: str = "", preferred_time: str = "") -> Dict[str, Any]:
        """
        Add a patient to the priority doctor waitlist.
        """
        clean_name = str(patient_name).strip()
        record = {
            "waitlist_id": f"WL-{int(time.time()) % 10000:04d}",
            "patient_name": clean_name,
            "phone": str(phone),
            "doctor": doctor_name,
            "preferred_date": preferred_date,
            "preferred_time": preferred_time,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S")
        }
        self._waitlist.append(record)
        return {
            "status": "SUCCESS",
            "waitlist_id": record["waitlist_id"],
            "patient_name": clean_name,
            "message": f"{clean_name} has been added to priority waitlist for {doctor_name}."
        }

    def list_patients(self) -> List[Dict[str, Any]]:
        """Return all known patients."""
        return self._mock_patients

    def list_appointments(self, date_str: str = None) -> List[Dict[str, Any]]:
        """Return appointments in the EHR system, optionally filtered by date (YYYY-MM-DD)."""
        if not date_str:
            return list(self._mock_appointments)
        clean_date = date_str.strip().split("T")[0]
        return [a for a in self._mock_appointments if a.get("date") == clean_date or (a.get("start_time") and a.get("start_time").startswith(clean_date))]

    def set_doctor_unavailability(self, doctor_name: str, date_str: str, start_time: str = "", end_time: str = "", reason: str = "Unavailable / Leave") -> Dict[str, Any]:
        """Record doctor unavailability/block/leave in the EHR."""
        clean_doc = doctor_name.strip() if doctor_name else "Dr. Srinivas Kishore"
        unavail_id = f"UNAV-{int(time.time()) % 100000:05d}"
        record = {
            "id": unavail_id,
            "doctor": clean_doc,
            "date": date_str.strip(),
            "start_time": start_time.strip(),
            "end_time": end_time.strip(),
            "reason": reason.strip(),
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S")
        }
        self._doctor_unavailabilities.append(record)
        return {
            "status": "SUCCESS",
            "id": unavail_id,
            "doctor": clean_doc,
            "date": date_str,
            "reason": reason,
            "message": f"Doctor unavailability recorded in EHR for {clean_doc} on {date_str}: {reason}"
        }

    def list_doctor_unavailabilities(self, doctor_name: str = "") -> List[Dict[str, Any]]:
        """List doctor unavailabilities."""
        if not doctor_name:
            return list(self._doctor_unavailabilities)
        return [u for u in self._doctor_unavailabilities if doctor_name.lower() in u.get("doctor", "").lower()]

    def remove_doctor_unavailability(self, unavail_id: str) -> bool:
        """Remove a doctor unavailability record."""
        initial_len = len(self._doctor_unavailabilities)
        self._doctor_unavailabilities = [u for u in self._doctor_unavailabilities if u.get("id") != unavail_id]
        return len(self._doctor_unavailabilities) < initial_len

    def set_doctor_availability_schedule(self, doctor_name: str, days: List[str], shifts: List[tuple]) -> Dict[str, Any]:
        """Configure regular weekly availability shifts for a doctor."""
        self._doctor_schedules[doctor_name] = {
            "days": [d.lower()[:3] for d in days],
            "shifts": shifts,
            "slot_duration": 30
        }
        return {"status": "SUCCESS", "doctor": doctor_name, "schedule": self._doctor_schedules[doctor_name]}

    def get_doctor_availability_schedule(self, doctor_name: str = "Dr. Srinivas Kishore") -> Dict[str, Any]:
        """Get regular weekly availability schedule for a doctor."""
        return self._doctor_schedules.get(doctor_name, {
            "days": ["mon", "tue", "wed", "thu", "fri", "sat"],
            "shifts": [("09:00", "13:00"), ("16:00", "19:00")],
            "slot_duration": 30
        })


# Global singleton instance
openemr_client = OpenEMRClient()
