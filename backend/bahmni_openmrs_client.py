"""
Bahmni / OpenMRS REST API Client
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
  1. Live Bahmni / OpenMRS instance (via HTTP REST with Session/Basic Auth)
  2. Built-in interactive Mock Sandbox (BAHMNI_OPENMRS_MOCK=1) for offline testing
"""

import os
import re
import json
import time
import datetime
import requests
from typing import Dict, List, Optional, Any


def is_bahmni_enabled() -> bool:
    """Return True if Bahmni / OpenMRS integration is enabled."""
    return os.environ.get("BAHMNI_OPENMRS_ENABLED", "1").strip().lower() in ("1", "true", "yes", "on")


def is_mock_mode() -> bool:
    """Return True if running in simulated sandbox mode."""
    return os.environ.get("BAHMNI_OPENMRS_MOCK", "0").strip().lower() in ("1", "true", "yes", "on")


class BahmniOpenMRSClient:
    """REST Client for Bahmni / OpenMRS EHR & Hospital Appointment Management."""

    def __init__(self, base_url: str = None, username: str = None, password: str = None):
        self.base_url = (base_url or os.environ.get("BAHMNI_OPENMRS_URL", "https://demo.standard.mybahmni.in/openmrs")).rstrip("/")
        self.username = username or os.environ.get("BAHMNI_OPENMRS_USERNAME", "superman")
        self.password = password or os.environ.get("BAHMNI_OPENMRS_PASSWORD", "Admin123")
        self.session = requests.Session()
        self.session.auth = (self.username, self.password)
        self.session.headers.update({"Content-Type": "application/json", "Accept": "application/json"})
        self._cached_id_type = None
        self._cached_location = None

        # Preloaded existing patients for instant lookup & demonstration (UniCare Hospitals)
        self._mock_patients: List[Dict[str, Any]] = [
            {
                "uuid": "pat-uuid-101",
                "identifier": "UNI2026-0012",
                "name": "Rajesh Sharma",
                "gender": "M",
                "age": 42,
                "phone": "9876543210",
                "city": "Hyderabad",
                "last_visit": "2026-08-10 with Dr. Deepak Thiriveedi (Endocrinology) for Type 2 Diabetes follow-up",
                "last_symptoms": "High fasting blood sugar & fatigue",
                "past_visits": [
                    {
                        "date": "2026-08-10",
                        "time": "18:00",
                        "doctor": "Dr. Deepak Thiriveedi",
                        "reason": "Diabetes review",
                        "diagnosis": "Type 2 Diabetes Mellitus - Under Control",
                        "prescriptions": ["Metformin 500mg (1-0-1)", "Glimepiride 1mg (1-0-0)"],
                        "status": "COMPLETED"
                    }
                ],
                "active_prescriptions": ["Metformin 500mg (1-0-1)", "Glimepiride 1mg (1-0-0)"],
                "lab_reports": [
                    {
                        "test_name": "HbA1c & Fasting Glucose",
                        "date": "2026-08-22",
                        "status": "APPROVED",
                        "summary": "HbA1c: 6.8% (Good control), Fasting Glucose: 118 mg/dL"
                    }
                ]
            },
            {
                "uuid": "pat-uuid-102",
                "identifier": "UNI2026-0045",
                "name": "Priya Patel",
                "gender": "F",
                "age": 31,
                "phone": "9123456789",
                "city": "Secunderabad",
                "last_visit": "2026-08-18 with Dr. A.N. Varuna Vyas (Gynecology & Obstetrics) for Routine Antenatal Checkup",
                "last_symptoms": "Antenatal checkup, second trimester",
                "past_visits": [
                    {
                        "date": "2026-08-18",
                        "time": "11:00",
                        "doctor": "Dr. A.N. Varuna Vyas",
                        "reason": "Antenatal checkup",
                        "diagnosis": "Healthy intrauterine pregnancy (22 weeks)",
                        "prescriptions": ["Folic Acid 5mg (1-0-0)", "Calcium Carbonate 500mg (0-1-0)"],
                        "status": "COMPLETED"
                    }
                ],
                "active_prescriptions": ["Folic Acid 5mg (1-0-0)", "Calcium Carbonate 500mg (0-1-0)"],
                "lab_reports": [
                    {
                        "test_name": "Obstetric Ultrasound (Anomaly Scan)",
                        "date": "2026-08-20",
                        "status": "APPROVED",
                        "summary": "Single live fetus in cephalic presentation. Normal anatomical survey."
                    }
                ]
            },
            {
                "uuid": "pat-uuid-103",
                "identifier": "UNI2026-0089",
                "name": "Sunita Verma",
                "gender": "F",
                "age": 28,
                "phone": "9849012345",
                "city": "Hyderabad",
                "last_visit": "2026-08-24 with Dr. Mereddy Veena (Pediatrics) for Baby immunization & mild cough",
                "last_symptoms": "Baby immunization & mild cough",
                "past_visits": [
                    {
                        "date": "2026-08-24",
                        "time": "10:30",
                        "doctor": "Dr. Mereddy Veena",
                        "reason": "Immunization & mild cough",
                        "diagnosis": "Mild Upper Respiratory Tract Infection",
                        "prescriptions": ["Paracetamol Drops 100mg/ml as needed", "Saline Nasal Drops"],
                        "status": "COMPLETED"
                    }
                ],
                "active_prescriptions": ["Saline Nasal Drops"],
                "lab_reports": []
            }
        ]

        # In-memory appointment registry (EHR OPD Queue)
        self._mock_appointments: List[Dict[str, Any]] = [
            {
                "booking_id": "UNI-70112",
                "token": "OPD-01",
                "patient_name": "Rajesh Sharma",
                "uhid": "UNI2026-0012",
                "phone": "9876543210",
                "doctor": "Dr. Deepak Thiriveedi",
                "date": "2026-08-29",
                "time": "18:00",
                "start_time": "2026-08-29T18:00:00+05:30",
                "service": "Endocrinology OPD Consultation",
                "reason": "Diabetes Follow up",
                "status": "CONFIRMED",
                "created_at": "2026-08-28 10:30:00"
            }
        ]

        self._waitlist: List[Dict[str, Any]] = []
        self._doctor_unavailabilities: List[Dict[str, Any]] = []
        self._doctor_schedules: Dict[str, Any] = {
            "Dr. A.N. Varuna Vyas": {
                "days": ["mon", "tue", "wed", "thu", "fri", "sat"],
                "shifts": [("10:00", "14:00"), ("17:00", "20:00")],
                "slot_duration": 30
            },
            "Dr. Mereddy Veena": {
                "days": ["mon", "tue", "wed", "thu", "fri", "sat"],
                "shifts": [("10:00", "14:00")],
                "slot_duration": 30
            },
            "Dr. M. Nitin Rao": {
                "days": ["mon", "tue", "wed", "thu", "fri", "sat"],
                "shifts": [("17:00", "20:00")],
                "slot_duration": 30
            },
            "Dr. Deepak Thiriveedi": {
                "days": ["mon", "tue", "wed", "thu", "fri", "sat"],
                "shifts": [("18:00", "20:00")],
                "slot_duration": 30
            }
        }
        self._load_persisted_store()

    def _store_path(self) -> str:
        base_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data")
        os.makedirs(base_dir, exist_ok=True)
        return os.path.join(base_dir, "bahmni_ehr_store.json")

    def _load_persisted_store(self):
        try:
            p = self._store_path()
            if os.path.exists(p):
                with open(p, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    persisted_pats = data.get("patients", [])
                    persisted_appts = data.get("appointments", [])
                    existing_pat_ids = {p.get("identifier") for p in self._mock_patients}
                    for p_obj in persisted_pats:
                        if p_obj.get("identifier") not in existing_pat_ids:
                            self._mock_patients.append(p_obj)
                            existing_pat_ids.add(p_obj.get("identifier"))
                    existing_appts = {a.get("booking_id") for a in self._mock_appointments}
                    for a_obj in persisted_appts:
                        if a_obj.get("booking_id") not in existing_appts:
                            self._mock_appointments.append(a_obj)
                            existing_appts.add(a_obj.get("booking_id"))
        except Exception as e:
            print(f"[BAHMNI-STORE] Load error: {e}")

    def _save_persisted_store(self):
        try:
            p = self._store_path()
            with open(p, "w", encoding="utf-8") as f:
                json.dump({
                    "patients": self._mock_patients,
                    "appointments": self._mock_appointments,
                    "updated_at": datetime.datetime.now().isoformat()
                }, f, indent=2)
        except Exception as e:
            print(f"[BAHMNI-STORE] Save error: {e}")

    def _ensure_authenticated(self):
        """Authenticate session with OpenMRS if needed."""
        try:
            url = f"{self.base_url}/ws/rest/v1/auth"
            r = self.session.get(url, auth=(self.username, self.password), timeout=5.0)
            if r.status_code == 200 and r.json().get("authenticated"):
                return True
        except Exception as e:
            print(f"[BAHMNI-AUTH] Session auth error: {e}")
        return False

    def _get_identifier_type_and_location(self):
        """Get or cache valid identifierType UUID and location UUID from OpenMRS."""
        if self._cached_id_type and self._cached_location:
            return self._cached_id_type, self._cached_location

        try:
            self._ensure_authenticated()
            r_id = self.session.get(f"{self.base_url}/ws/rest/v1/patientidentifiertype", timeout=5.0)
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
            print(f"[BAHMNI-METADATA] Failed to fetch ID type or location: {e}")

        # Defaults if fetch failed
        self._cached_id_type = self._cached_id_type or "d3153eb0-5e07-11ef-8f7c-0242ac120002"
        self._cached_location = self._cached_location or "72636eba-29bf-4d6c-97c4-4b04d87a95b5"
        return self._cached_id_type, self._cached_location

    def _enrich_patient_summary(self, p: Dict[str, Any]) -> Dict[str, Any]:
        """Enrich patient record with past visits history and latest symptoms."""
        if not p:
            return p
        p_uhid = p.get("identifier")
        p_phone = p.get("phone")
        if "past_visits" not in p or not p["past_visits"]:
            p["past_visits"] = []
            for a in self._mock_appointments:
                if (p_uhid and a.get("uhid") == p_uhid) or (p_phone and p_phone in str(a.get("phone", ""))):
                    p["past_visits"].append({
                        "date": a.get("date"),
                        "time": a.get("time"),
                        "doctor": a.get("doctor"),
                        "reason": a.get("reason", "Consultation"),
                        "status": a.get("status", "CONFIRMED"),
                        "gcal_event_id": a.get("gcal_event_id", "")
                    })
        if p["past_visits"]:
            last_v = p["past_visits"][-1]
            p["last_visit"] = f"{last_v.get('date')} with {last_v.get('doctor')} for {last_v.get('reason')}"
            p["last_symptoms"] = last_v.get("reason")
            p["last_doctor"] = last_v.get("doctor")
            p["last_date"] = last_v.get("date")
        p["patient_type"] = "returning"
        return p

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
                return self._enrich_patient_summary(p)
            p_digits = re.sub(r'\D', '', str(p.get("phone", "")))
            if digits_only and len(digits_only) >= 8:
                if digits_only[-10:] in p_digits or (len(p_digits) >= 10 and p_digits[-10:] in digits_only):
                    return self._enrich_patient_summary(p)
            if clean_q in p.get("name", "").lower():
                return self._enrich_patient_summary(p)

        if is_mock_mode():
            return None

        # 2. Live OpenMRS REST API Query
        try:
            self._ensure_authenticated()
            url = f"{self.base_url}/ws/rest/v1/patient?q={requests.utils.quote(clean_q)}&v=full"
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
                        "past_visits": [],
                        "raw": p
                    }
                    found_pat = self._enrich_patient_summary(found_pat)
                    # Cache in memory
                    self._mock_patients.append(found_pat)
                    return found_pat
            return None
        except Exception as e:
            print(f"[BAHMNI-OPENMRS] Lookup error for {query}: {e}")
            return None

    def register_patient(self, name: str, phone: str = "", gender: str = "U", age: int = 30, city: str = "Hyderabad") -> Dict[str, Any]:
        """
        Register a new patient in Bahmni / OpenMRS and return the generated UHID.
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
            self._save_persisted_store()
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

            p_resp = self.session.post(f"{self.base_url}/ws/rest/v1/person", json=person_payload, timeout=6.0)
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

            pat_resp = self.session.post(f"{self.base_url}/ws/rest/v1/patient", json=patient_payload, timeout=6.0)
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
                self._save_persisted_store()
                # Auto-start active OPD Visit & Consultation Encounter in Bahmni EMR under OPD-1
                try:
                    self._start_active_opd_visit(person_uuid, "OPD-1")
                except Exception:
                    pass

                return {
                    "status": "SUCCESS",
                    "identifier": ident,
                    "uuid": person_uuid,
                    "name": clean_name,
                    "message": f"Patient '{clean_name}' successfully registered in live Bahmni OpenMRS with UHID: {ident}"
                }
            else:
                return {
                    "status": "ERROR",
                    "message": f"Failed to register Patient in OpenMRS: HTTP {pat_resp.status_code}"
                }
        except Exception as e:
            return {"status": "ERROR", "message": f"Exception registering patient: {e}"}

    def get_all_patients(self) -> List[Dict[str, Any]]:
        """Fetch all patients from live Bahmni OpenMRS and local cache."""
        if not is_mock_mode():
            try:
                self._ensure_authenticated()
                resp = self.session.get(f"{self.base_url}/ws/rest/v1/patient?q=AIG&v=full", timeout=5.0)
                if resp.status_code == 200:
                    results = resp.json().get("results", [])
                    for p in results:
                        person = p.get("person", {})
                        name_obj = person.get("preferredName", {}) or {}
                        given = name_obj.get("givenName", "")
                        family = name_obj.get("familyName", "")
                        full_name = f"{given} {family}".strip()
                        identifier = (p.get("identifiers") or [{}])[0].get("identifier", "")
                        if identifier and not any(mp.get("identifier") == identifier for mp in self._mock_patients):
                            self._mock_patients.append({
                                "uuid": p.get("uuid"),
                                "identifier": identifier,
                                "name": full_name or p.get("display", "Unknown"),
                                "gender": person.get("gender", "U"),
                                "age": person.get("age", "N/A"),
                                "phone": "",
                                "city": (person.get("preferredAddress") or {}).get("cityVillage", "Hyderabad"),
                                "last_visit": "Live Bahmni OpenMRS Record",
                                "active_prescriptions": [],
                                "lab_reports": []
                            })
            except Exception as e:
                print(f"[BAHMNI] Live fetch all patients error: {e}")
        return self._mock_patients

    def _start_active_opd_visit(self, patient_uuid: str, location_name: str = "OPD-1") -> Optional[Dict[str, Any]]:
        """
        Start an active OPD Visit and Consultation Encounter in Bahmni OpenMRS
        so the patient appears live in the Bahmni Clinical Dashboard under OPD-1 / All Patients.
        """
        if is_mock_mode() or not patient_uuid:
            return None

        try:
            self._ensure_authenticated()
            loc_hospital = "72636eba-29bf-4d6c-97c4-4b04d87a95b5" # Bahmni Hospital (default facility location)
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
            existing_resp = self.session.get(f"{self.base_url}/ws/rest/v1/visit?patient={patient_uuid}&includeInactive=false", timeout=6.0)
            visit_uuid = None
            if existing_resp.status_code == 200:
                active_list = existing_resp.json().get("results", [])
                if active_list:
                    visit_uuid = active_list[0].get("uuid")
                    print(f"[BAHMNI-EMR] Patient {patient_uuid} already has active Visit {visit_uuid} - reusing existing visit.")

            # Step 1: Create active Visit only if none currently active
            if not visit_uuid:
                v_payload = {
                    "patient": patient_uuid,
                    "visitType": visit_type_opd,
                    "location": loc_hospital
                }
                v_resp = self.session.post(f"{self.base_url}/ws/rest/v1/visit", json=v_payload, timeout=6.0)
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
                self.session.post(f"{self.base_url}/ws/rest/v1/encounter", json=enc_payload, timeout=6.0)

            print(f"[BAHMNI-EMR] Active OPD Visit verified for patient {patient_uuid} in {location_name} (Visit: {visit_uuid})")
            return {"visit_uuid": visit_uuid}
        except Exception as e:
            print(f"[BAHMNI-EMR] Failed to start active OPD visit: {e}")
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
                url = f"{self.base_url}/ws/rest/v1/observation?patient={pat_uuid}&v=full"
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
            print(f"[BAHMNI-LABS] Error fetching live obs: {e}")

        return {
            "status": "NO_REPORTS",
            "patient_name": patient["name"],
            "identifier": patient.get("identifier", ""),
            "message": f"No recent diagnostic reports on file for {patient['name']} (UHID: {patient.get('identifier', '')})."
        }

    def check_availability(self, doctor_name: str, date_str: str, time_str: str = "") -> Dict[str, Any]:
        """
        Check OPD appointment slot availability for a doctor in Bahmni EHR.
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
        afternoon_slots = ["13:00", "13:30", "14:00", "14:30", "15:00", "15:30"]
        evening_slots = ["16:00", "16:30", "17:00", "17:30", "18:00", "18:30"]
        all_day_slots = morning_slots + afternoon_slots + evening_slots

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
                if not (9 <= hour < 19):
                    return {
                        "status": "success",
                        "result": f"OUTSIDE_OPD: Requested time {clean_time} is outside regular OPD hours. OPD timings are 09:00 to 19:00. Available slots: {', '.join(free_slots[:4])}."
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

    def book_appointment(self, patient_query: str, doctor_name: str, date_str: str, time_str: str, reason: str = "ENT Consultation", service_type: str = "ENT Consultation", phone: str = "", gcal_event_id: str = "") -> Dict[str, Any]:
        """
        Book an OPD appointment in Bahmni / OpenMRS, generate a token, and link Google Calendar event ID.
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
            "gcal_event_id": gcal_event_id,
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

        # Update visit history in patient record
        p_match = self.lookup_patient(uhid) or self.lookup_patient(patient_name) or (self.lookup_patient(phone) if phone else None)
        if p_match:
            if "past_visits" not in p_match:
                p_match["past_visits"] = []
            p_match["past_visits"].append({
                "date": clean_date,
                "time": clean_time,
                "doctor": clean_doc,
                "reason": reason,
                "gcal_event_id": gcal_event_id,
                "status": "CONFIRMED",
                "booking_id": booking_id
            })
            p_match["last_visit"] = f"{clean_date} with {clean_doc} for {reason}"
            p_match["last_symptoms"] = reason
            p_match["last_doctor"] = clean_doc

        self._save_persisted_store()

        # Trigger active OPD Visit & Consultation Encounter in Bahmni EMR under OPD-1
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
            c_p10 = clean_p[-10:] if len(clean_p) >= 10 else clean_p

            matched_id = None
            existing_ctx = {}

            # 1. Check if row exists with booking_id or gcal_event_id
            if booking_id:
                try:
                    ex_b = sb.table("follow_up_leads").select("id,context_json").eq("source_uid", booking_id).limit(1).execute()
                    if ex_b.data:
                        matched_id = ex_b.data[0]["id"]
                        existing_ctx = ex_b.data[0].get("context_json") or {}
                except Exception:
                    pass

            # 2. Check by phone + start_iso within 15 mins
            if not matched_id and c_p10 and start_iso:
                try:
                    a_dt = datetime.datetime.fromisoformat(start_iso.replace("Z", "+00:00"))
                    win_start = (a_dt - datetime.timedelta(minutes=15)).isoformat()
                    win_end = (a_dt + datetime.timedelta(minutes=15)).isoformat()
                    cand_res = sb.table("follow_up_leads").select("id,phone,context_json")\
                        .gte("appointment_at", win_start)\
                        .lte("appointment_at", win_end)\
                        .execute()
                    for cand in (cand_res.data or []):
                        cand_p = re.sub(r'\D', '', str(cand.get("phone") or ""))[-10:]
                        if cand_p == c_p10:
                            matched_id = cand["id"]
                            existing_ctx = cand.get("context_json") or {}
                            break
                except Exception:
                    pass

            merged_ctx = dict(existing_ctx) if isinstance(existing_ctx, dict) else {}
            merged_ctx.update({
                "doctor_name": clean_doc,
                "token": token_num or merged_ctx.get("token"),
                "uhid": uhid or merged_ctx.get("uhid"),
                "booking_id": booking_id,
                "gcal_event_id": gcal_event_id or merged_ctx.get("gcal_event_id") or merged_ctx.get("_gcal_event_id"),
                "_gcal_event_id": gcal_event_id or merged_ctx.get("_gcal_event_id") or merged_ctx.get("gcal_event_id"),
                "service": service_type,
                "is_concierge": False
            })

            if matched_id:
                sb.table("follow_up_leads").update({
                    "source": "bahmni_ehr",
                    "reason": reason or "OPD Consultation",
                    "source_uid": booking_id,
                    "patient_name": patient_name,
                    "status": "scheduled",
                    "context_json": merged_ctx
                }).eq("id", matched_id).execute()
            else:
                sb.table("follow_up_leads").insert({
                    "user_id": u_id,
                    "source": "bahmni_ehr",
                    "reason": reason or "OPD Consultation",
                    "source_uid": booking_id,
                    "patient_name": patient_name,
                    "phone": lead_phone,
                    "appointment_at": start_iso,
                    "status": "scheduled",
                    "context_json": merged_ctx
                }).execute()
        except Exception as _sb_err:
            pass

        return {
            "status": "SUCCESSFUL",
            "booking_id": booking_id,
            "gcal_event_id": gcal_event_id,
            "token_number": token_num,
            "patient_name": patient_name,
            "uhid": uhid,
            "doctor": clean_doc,
            "date": clean_date,
            "time": clean_time,
            "start_time": start_iso,
            "message": (
                f"CONFIRMED! Appointment successfully booked in Bahmni EHR for {patient_name} with {clean_doc} "
                f"on {clean_date} at {clean_time}. Token Number: {token_num} (UHID: {uhid}, Booking ID: {booking_id})."
            )
        }

    def find_appointment(self, query: str = "", date_str: str = "", time_str: str = "") -> Optional[Dict[str, Any]]:
        """
        Find an appointment by Google Calendar Event ID, UHID, phone number, patient name, or booking ID.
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
                if appt.get("gcal_event_id") and clean_q == appt.get("gcal_event_id").lower():
                    matches_identity = True
                elif clean_q == appt.get("booking_id", "").lower():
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
                    if (appt.get("gcal_event_id") and clean_q == appt.get("gcal_event_id").lower()) or \
                       clean_q in appt.get("uhid", "").lower() or \
                       clean_q in appt.get("patient_name", "").lower() or \
                       (digits and len(digits) >= 8 and digits[-10:] in appt.get("phone", "")):
                        return appt

        return None

    def reschedule_appointment(self, query_or_booking_id: str = "", new_start_time: str = "", doctor_name: str = "", booking_id: str = "", new_date_str: str = "", new_time_str: str = "", gcal_event_id: str = "", phone: str = "", patient_name: str = "") -> Dict[str, Any]:
        """
        Reschedule an existing Bahmni EHR appointment to a new date and time.
        """
        target_id = gcal_event_id or booking_id or query_or_booking_id
        appt = None
        if target_id:
            appt = self.find_appointment(target_id)
        if not appt and phone:
            appt = self.find_appointment(phone)
        if not appt and patient_name:
            appt = self.find_appointment(patient_name)

        if not appt:
            return {
                "status": "FAILED",
                "message": f"Reschedule FAILED: No active appointment found for '{target_id or phone or patient_name}'."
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

        # Update appointment record
        appt["date"] = new_date
        appt["time"] = new_time
        appt["start_time"] = f"{new_date}T{new_time}:00+05:30"
        if doctor_name:
            appt["doctor"] = doctor_name
        if gcal_event_id:
            appt["gcal_event_id"] = gcal_event_id
        appt["status"] = "CONFIRMED"
        appt["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")

        # Update in patient's past_visits
        p_uhid = appt.get("uhid")
        if p_uhid:
            p = self.lookup_patient(p_uhid)
            if p and "past_visits" in p:
                for v in p["past_visits"]:
                    if v.get("booking_id") == appt.get("booking_id") or (v.get("gcal_event_id") and v.get("gcal_event_id") == appt.get("gcal_event_id")):
                        v["date"] = new_date
                        v["time"] = new_time
                        v["status"] = "CONFIRMED"
                p["last_visit"] = f"{new_date} with {appt.get('doctor')} for {appt.get('reason', 'Consultation')} (Rescheduled)"

        self._save_persisted_store()
        print(f"[BAHMNI-EHR] Rescheduled appointment {appt.get('booking_id')} to {new_date} at {new_time}")

        # Synchronize reschedule to Supabase follow_up_leads table
        try:
            from backend.supabase_client import supabase as sb
            b_booking_id = appt.get("booking_id")
            b_gcal_id = appt.get("gcal_event_id") or gcal_event_id
            b_phone = appt.get("phone") or phone
            lead_row = None
            if b_booking_id:
                lr = sb.table("follow_up_leads").select("id, context_json").eq("source_uid", b_booking_id).limit(1).execute()
                if lr.data:
                    lead_row = lr.data[0]
            if not lead_row and b_gcal_id:
                lr = sb.table("follow_up_leads").select("id, context_json").eq("source_uid", b_gcal_id).limit(1).execute()
                if lr.data:
                    lead_row = lr.data[0]
            if not lead_row and b_phone:
                digits = re.sub(r'\D', '', str(b_phone))
                p10 = digits[-10:] if len(digits) >= 10 else digits
                if p10:
                    lr = sb.table("follow_up_leads").select("id, context_json").ilike("phone", f"%{p10}%").neq("status", "cancelled").order("appointment_at", desc=True).limit(1).execute()
                    if lr.data:
                        lead_row = lr.data[0]

            if lead_row:
                lead_id = lead_row["id"]
                ctx = dict(lead_row.get("context_json") or {})
                ctx["rescheduled_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                ctx["date"] = new_date
                ctx["time"] = new_time
                ctx["appointment_time"] = appt["start_time"]
                if b_gcal_id:
                    ctx["_gcal_event_id"] = b_gcal_id
                sb.table("follow_up_leads").update({
                    "appointment_at": appt["start_time"],
                    "status": "scheduled",
                    "context_json": ctx
                }).eq("id", lead_id).execute()
                print(f"[BAHMNI-EHR] Updated follow_up_leads {lead_id} to new appointment time {appt['start_time']}")
        except Exception as _sb_err:
            print(f"[BAHMNI-EHR] Notice: follow_up_leads update skipped: {_sb_err}")

        return {
            "status": "SUCCESSFUL",
            "booking_id": appt.get("booking_id"),
            "gcal_event_id": appt.get("gcal_event_id", ""),
            "token_number": appt.get("token"),
            "patient_name": appt.get("patient_name"),
            "uhid": appt.get("uhid"),
            "doctor": appt.get("doctor"),
            "date": new_date,
            "time": new_time,
            "new_date": new_date,
            "new_time": new_time,
            "start_time": appt["start_time"],
            "new_start_time": appt["start_time"],
            "message": (
                f"SUCCESSFUL! Appointment for {appt.get('patient_name')} (UHID: {appt.get('uhid')}) has been rescheduled to "
                f"{new_date} at {new_time} with {appt.get('doctor')}."
            )
        }

    def cancel_appointment(self, query_or_booking_id: str = "", reason: str = "Patient requested cancellation", gcal_event_id: str = "") -> Dict[str, Any]:
        """
        Cancel an existing Bahmni EHR appointment.
        """
        target_id = gcal_event_id or query_or_booking_id
        clean_target = str(target_id).strip().lower()
        cancelled_any = False
        last_cancelled = None

        for appt in self._mock_appointments:
            if appt.get("status") == "CANCELLED":
                continue
            is_match = False
            if gcal_event_id and appt.get("gcal_event_id") and appt.get("gcal_event_id").lower() == gcal_event_id.lower():
                is_match = True
            elif clean_target:
                if appt.get("booking_id", "").lower() == clean_target:
                    is_match = True
                elif appt.get("gcal_event_id") and appt.get("gcal_event_id").lower() == clean_target:
                    is_match = True
                elif appt.get("uhid", "").lower() == clean_target:
                    is_match = True

            if is_match:
                appt["status"] = "CANCELLED"
                appt["cancellation_reason"] = reason
                appt["cancelled_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                if gcal_event_id:
                    appt["gcal_event_id"] = gcal_event_id
                cancelled_any = True
                last_cancelled = appt

                # Update in patient's past_visits
                p_uhid = appt.get("uhid")
                if p_uhid:
                    p = self.lookup_patient(p_uhid)
                    if p and "past_visits" in p:
                        for v in p["past_visits"]:
                            if v.get("booking_id") == appt.get("booking_id") or (v.get("gcal_event_id") and v.get("gcal_event_id") == appt.get("gcal_event_id")):
                                v["status"] = "CANCELLED"
                                v["cancellation_reason"] = reason

        if not cancelled_any:
            # Fallback to find_appointment
            appt = self.find_appointment(target_id)
            if not appt:
                return {
                    "status": "FAILED",
                    "message": f"Cancellation FAILED: No active appointment found for '{target_id}'."
                }
            appt["status"] = "CANCELLED"
            appt["cancellation_reason"] = reason
            appt["cancelled_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            if gcal_event_id:
                appt["gcal_event_id"] = gcal_event_id
            last_cancelled = appt

        self._save_persisted_store()
        print(f"[BAHMNI-EHR] Cancelled appointment {last_cancelled.get('booking_id')} in EHR")

        return {
            "status": "SUCCESSFUL",
            "booking_id": last_cancelled.get("booking_id"),
            "gcal_event_id": last_cancelled.get("gcal_event_id", ""),
            "token_number": last_cancelled.get("token"),
            "patient_name": last_cancelled.get("patient_name"),
            "uhid": last_cancelled.get("uhid"),
            "message": (
                f"Appointment {last_cancelled.get('booking_id')} for {last_cancelled.get('patient_name')} on {last_cancelled.get('date')} at {last_cancelled.get('time')} "
                f"has been cancelled successfully in Bahmni EHR."
            )
        }

    def update_appointment(self, query_or_booking_id: str, new_reason: str = "", new_doctor_name: str = "", new_patient_notes: str = "") -> Dict[str, Any]:
        """
        Update notes, doctor, or symptoms for an existing Bahmni EHR appointment.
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
bahmni_client = BahmniOpenMRSClient()
