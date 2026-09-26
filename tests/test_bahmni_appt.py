import sys
sys.path.append(".")
from backend.bahmni_openmrs_client import bahmni_client

print("Testing Bahmni appointment booking directly...")

# Step 1: Create a patient first to ensure we have a valid UHID
print("Registering test patient...")
pat = bahmni_client.register_patient("Test Appointment Check", "9999999999")
print("Patient result:", pat)

if pat.get("status") == "SUCCESS" and "identifier" in pat:
    uhid = pat["identifier"]
    print(f"Booking appointment for {uhid}...")
    
    # We will try to book an appointment
    try:
        appt = bahmni_client.book_appointment(uhid, "Dr. Srinivas Kishore", "2026-08-26", "10:00")
        print("Appointment result:", appt)
    except Exception as e:
        print("Exception during booking:", e)
else:
    print("Failed to create patient.")
