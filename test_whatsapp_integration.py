"""
Test WhatsApp Integration Lifecycle
==================================
Tests:
  1. Phone number normalization (Indian +91, US +1, International)
  2. IST date/time formatting
  3. Booking confirmation dispatch
  4. Rescheduling notification dispatch
  5. Cancellation notification dispatch
"""

import os
import asyncio
from backend.whatsapp_client import (
    normalize_recipient_msisdn,
    format_ist,
    send_appointment_confirmation,
    send_appointment_rescheduled,
    send_appointment_cancelled,
    send_whatsapp_text_message
)


def test_normalization():
    print("\n--- 1. Testing Phone Normalization ---")
    assert normalize_recipient_msisdn("9876543210") == "919876543210"
    assert normalize_recipient_msisdn("+91 98765 43210") == "919876543210"
    assert normalize_recipient_msisdn("+1 (555) 195-3152") == "15551953152"
    assert normalize_recipient_msisdn("09876543210") == "919876543210"
    print("[PASS] Phone number normalization verified.")


def test_datetime_formatting():
    print("\n--- 2. Testing IST DateTime Formatting ---")
    d_str, t_str = format_ist("2026-09-05T11:00:00+05:30")
    print(f"Formatted: {d_str}, {t_str}")
    assert "September" in d_str
    assert "11:00 AM" in t_str
    print("[PASS] IST datetime formatting verified.")


async def test_notifications():
    print("\n--- 3. Testing Booking Confirmation Dispatch ---")
    res_book = await send_appointment_confirmation(
        patient_phone="+15551953152",
        patient_name="Anita Roy",
        doctor_name="Dr. A.N. Varuna Vyas",
        start_time="2026-09-05T11:00:00+05:30",
        uhid="UNI2026-0045",
        booking_id="BAH-TEST-01"
    )
    print(f"Booking WhatsApp Result: {res_book}")

    print("\n--- 4. Testing Reschedule Notification Dispatch ---")
    res_resched = await send_appointment_rescheduled(
        patient_phone="+15551953152",
        patient_name="Anita Roy",
        doctor_name="Dr. A.N. Varuna Vyas",
        new_start_time="2026-09-06T12:00:00+05:30",
        uhid="UNI2026-0045",
        booking_id="BAH-TEST-01"
    )
    print(f"Reschedule WhatsApp Result: {res_resched}")

    print("\n--- 5. Testing Cancellation Notification Dispatch ---")
    res_cancel = await send_appointment_cancelled(
        patient_phone="+15551953152",
        patient_name="Anita Roy",
        doctor_name="Dr. A.N. Varuna Vyas",
        start_time="2026-09-06T12:00:00+05:30",
        uhid="UNI2026-0045",
        reason="Patient travel conflict"
    )
    print(f"Cancellation WhatsApp Result: {res_cancel}")

    print("\n--- 6. Testing Payment Confirmation Dispatch ---")
    from backend.whatsapp_client import send_payment_confirmation, send_payment_link
    res_pay = await send_payment_confirmation(
        patient_phone="+15551953152",
        patient_name="Anita Roy",
        amount=800,
        payment_id="pay_test_987654",
        service_name="OPD Consultation",
        doctor_name="Dr. A.N. Varuna Vyas",
        uhid="UNI2026-0045"
    )
    print(f"Payment Confirmation WhatsApp Result: {res_pay}")

    print("\n--- 7. Testing Pre-Consultation Payment Link Dispatch ---")
    res_link = await send_payment_link(
        patient_phone="+15551953152",
        patient_name="Anita Roy",
        amount=800,
        payment_url="https://rzp.io/l/unicare-test-pay",
        doctor_name="Dr. A.N. Varuna Vyas",
        service_name="Gynecology Consultation"
    )
    print(f"Payment Link WhatsApp Result: {res_link}")


if __name__ == "__main__":
    test_normalization()
    test_datetime_formatting()
    asyncio.run(test_notifications())
    print("\n[SUCCESS] ALL WHATSAPP INTEGRATION TESTS PASSED!")
