"""
Test Universal EHR Bridge
=========================
Validates all 5 core EHR functions:
  1. Patient ID / UHID / Phone Verification & Clinical History Lookup
  2. Patient Registration (UHID generation)
  3. Appointment Booking (EHR + Calendar)
  4. Appointment Rescheduling (EHR + Calendar)
  5. Appointment Cancellation (EHR + Calendar)
  6. Provider Swapping (Bahmni, Webhook, FHIR modes)
"""

import os
import json
from backend.ehr_bridge import ehr_bridge, UniversalEHRBridge


def test_patient_lookup_by_uhid():
    print("\n--- 1. Testing Patient Lookup by UHID (UNI2026-0012) ---")
    pat = ehr_bridge.lookup_patient("UNI2026-0012")
    print("Lookup result:", json.dumps(pat, indent=2))
    assert pat.get("status") == "FOUND"
    assert pat.get("name") == "Rajesh Sharma"
    assert pat.get("uhid") == "UNI2026-0012"
    assert "Diabetes" in str(pat.get("last_visit"))


def test_patient_lookup_by_phone():
    print("\n--- 2. Testing Patient Lookup by Phone (9123456789) ---")
    pat = ehr_bridge.lookup_patient("9123456789")
    print("Lookup result:", json.dumps(pat, indent=2))
    assert pat.get("status") == "FOUND"
    assert pat.get("name") == "Priya Patel"
    assert pat.get("uhid") == "UNI2026-0045"
    assert "Varuna" in str(pat.get("last_visit"))


def test_patient_registration():
    print("\n--- 3. Testing New Patient Registration ---")
    res = ehr_bridge.register_patient(
        name="Anil Kumar",
        phone="9988776655",
        gender="M",
        age=35,
        city="Hyderabad"
    )
    print("Registration result:", json.dumps(res, indent=2))
    assert res.get("status") == "SUCCESS"
    assert res.get("identifier") is not None


def test_appointment_booking_and_ehr_sync():
    print("\n--- 4. Testing Appointment Booking ---")
    import time
    # Always ensure a valid non-Sunday date (e.g. Wednesday 2026-10-21)
    target_date = "2026-10-21"
    res = ehr_bridge.book_appointment(
        patient_query="UNI2026-0012",
        doctor_name="Dr. Deepak Thiriveedi",
        date=target_date,
        time="18:30",
        reason="Follow up blood sugar",
        phone="9876543210",
        customer_name="Rajesh Sharma",
        uhid="UNI2026-0012"
    )
    print("Booking result:", json.dumps(res, indent=2))
    assert res.get("status") in ("CONFIRMED", "SUCCESS", "SUCCESSFUL")
    assert "Dr. Deepak Thiriveedi" in res.get("message", "") or res.get("doctor") == "Dr. Deepak Thiriveedi"


def test_appointment_rescheduling():
    print("\n--- 5. Testing Appointment Rescheduling ---")
    res = ehr_bridge.reschedule_appointment(
        query_or_booking_id="UNI2026-0012",
        new_date="2026-09-02",
        new_time="19:00",
        doctor_name="Dr. Deepak Thiriveedi"
    )
    print("Reschedule result:", json.dumps(res, indent=2))
    assert res.get("status") in ("RESCHEDULED", "SUCCESS", "SUCCESSFUL")


def test_appointment_cancellation():
    print("\n--- 6. Testing Appointment Cancellation ---")
    res = ehr_bridge.cancel_appointment(
        query_or_booking_id="UNI2026-0012",
        reason="Patient has travel conflict"
    )
    print("Cancellation result:", json.dumps(res, indent=2))
    assert res.get("status") in ("CANCELLED", "SUCCESS", "SUCCESSFUL")


def test_custom_webhook_mode():
    print("\n--- 7. Testing Custom Webhook Provider Fallback ---")
    custom_bridge = UniversalEHRBridge(provider="webhook")  # no external URL -> fallback provider
    res = custom_bridge.book_appointment(
        patient_query="PAT-99",
        doctor_name="Dr. A.N. Varuna Vyas",
        date="2026-09-05",
        time="11:00",
        phone="9988776655",
        customer_name="Anita Roy"
    )
    print("Webhook provider result:", json.dumps(res, indent=2))
    assert res.get("status") == "CONFIRMED"
    assert "Anita Roy" in res.get("message", "")


if __name__ == "__main__":
    test_patient_lookup_by_uhid()
    test_patient_lookup_by_phone()
    test_patient_registration()
    test_appointment_booking_and_ehr_sync()
    test_appointment_rescheduling()
    test_appointment_cancellation()
    test_custom_webhook_mode()
    print("\n[SUCCESS] ALL UNIVERSAL EHR BRIDGE TESTS PASSED!")
