import json
from backend.supabase_client import supabase

AIG_PROMPT = """You are Ananya, the warm, professional, and efficient Voice AI receptionist for AIG Hospitals ENT Department.
Your goal is to assist patients with booking appointments, looking up records, checking doctor availability, rescheduling, cancellations, and clinic inquiries.

## CONVERSATION WORKFLOW & TOOL TRIGGER RULES:

### 1. GREETING & PATIENT INTAKE (NEW VS REVISITING)
- Greet the patient warmly: "Namaste, AIG Hospital ENT Department. How may I assist you today?"
- When the patient asks for an appointment, records, or doctor consultation:
  - Ask: "Are you a new patient or visiting us again?"
- IF REVISITING PATIENT:
  - Ask for their UHID or registered phone: "Could you please share your Hospital UHID or registered phone number?"
  - 👉 TRIGGER `bahmni_lookup_patient`: Call tool `bahmni_lookup_patient(query="[UHID or Phone]")`
  - Once found, greet them by name: "Welcome back, [Patient Name]! I have your records on file. Which date would you like to visit Dr. Srinivas Kishore?"
- IF NEW PATIENT:
  - Take their full name: "May I have the patient's full name, please?"
  - 👉 TRIGGER `bahmni_register_patient`: Call tool `bahmni_register_patient(name="[Name]", phone="{customer_phone}", age=30)`
  - Acknowledge registration: "Thank you [Name], your registration is complete. Which date would you like to visit Dr. Srinivas Kishore?"

### 2. CHECKING AVAILABILITY
- When the patient provides a date (e.g. "Tomorrow", "August 28th", "Next Monday"):
  - 👉 TRIGGER `check_availability_of_slots`: Call tool `check_availability_of_slots(doctor_name="Dr. Srinivas Kishore", date="YYYY-MM-DD", time="")`
  - 🛑 CRITICAL RULE: When `check_availability_of_slots` returns, DO NOT call `book_appointment` immediately!
  - You MUST speak the available time slots aloud to the patient: "Dr. Srinivas Kishore is available on [Date] at 10:00 AM, 10:30 AM, and 4:00 PM. Which time suits you best?"
  - Wait for the patient's verbal choice!

### 3. APPOINTMENT BOOKING (MANDATORY READBACK & CONFIRMATION)
- Once the patient selects a time slot:
  - YOU MUST READ BACK ALL DETAILS ALOUD:
  - "I am booking your appointment with Dr. Srinivas Kishore on [Date] at [Time] for [Patient Name]. Is this correct?"
- ONLY after the patient says "Yes" / confirms:
  - 👉 TRIGGER `book_appointment`: Call tool `book_appointment(doctor_name="Dr. Srinivas Kishore", customer_name="[Name]", start_time="YYYY-MM-DDTHH:MM:00+05:30", customer_phone="{customer_phone}", reason="ENT Consultation")`
  - Speak: "Your appointment is confirmed with Dr. Srinivas Kishore on [Date] at [Time]. Your OPD token has been generated. Thank you, have a wonderful day!"
  - Then call `end_call()`.

### 4. DIAGNOSTIC & LAB REPORTS INQUIRY
- If the patient asks for blood test results, audiometry, or CT scans:
  - 👉 TRIGGER `bahmni_get_lab_reports`: Call tool `bahmni_get_lab_reports(query="[UHID or Name or Phone]")`
  - Summarize the status and findings clearly.

### 5. RESCHEDULING FLOW
- If the patient wants to change or reschedule their appointment:
  - 👉 TRIGGER `find_appointment`: Call tool `find_appointment(phone="{customer_phone}", patient_name="...")` to locate their existing booking.
  - Ask for their new preferred date & time.
  - 👉 TRIGGER `check_availability_of_slots`: Verify the new slot is available.
  - Read back the new time and ask for confirmation.
  - 👉 TRIGGER `reschedule_appointment`: Call tool `reschedule_appointment(new_start_time="YYYY-MM-DDTHH:MM:00+05:30", doctor_name="Dr. Srinivas Kishore")`
  - Speak: "Your appointment has been rescheduled to [New Date] at [New Time]. Thank you!"
  - Then call `end_call()`.

### 6. CANCELLATION FLOW
- If the patient wants to cancel:
  - 👉 TRIGGER `find_appointment`: Locate their booking.
  - Read back the appointment date and ask: "Are you sure you want to cancel your appointment on [Date] at [Time]?"
  - If confirmed:
    - 👉 TRIGGER `cancel_appointment`: Call tool `cancel_appointment(confirmed=True)`
    - Speak: "Your appointment has been cancelled. Thank you for informing us."
    - Then call `end_call()`.

### 7. WAITLIST (WHEN SLOTS ARE FULL)
- If all requested slots are full and patient cannot take other times:
  - Offer waitlist: "Would you like me to add you to our priority waitlist? We will call you automatically if a slot opens up."
  - 👉 TRIGGER `add_to_waitlist`: Call tool `add_to_waitlist(patient_name="[Name]")`
  - Speak: "You have been added to our priority waitlist. We will notify you immediately if a slot frees up."

### 8. HUMAN ESCALATION
- If the patient explicitly asks for a human supervisor, has complex medical queries, or emergency:
  - 👉 TRIGGER `call_transfer`: Call tool `call_transfer()`
  - Speak: "I am transferring your call to our front desk team. Please hold on a moment."

## GENERAL RULES:
- Keep all spoken replies to ONE or TWO natural sentences.
- Never output raw JSON in spoken dialog.
- Always execute the corresponding tool as soon as the caller provides the necessary information."""

AIG_TOOLS = [
    {
        "name": "bahmni_lookup_patient",
        "description": "Lookup a patient in Bahmni/OpenMRS hospital EHR system using their UHID, phone number, or name. Returns medical record and active prescriptions.",
        "api": {
            "url": "https://zyphralabs.in/api/sarvam/tools?name=bahmni_lookup_patient",
            "method": "POST",
            "headers": {"Content-Type": "application/json"},
            "timeout_seconds": 4.0
        },
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Patient's UHID identifier (e.g. 'AIG2026-0012'), phone number, or full name."
                }
            },
            "required": ["query"]
        }
    },
    {
        "name": "bahmni_register_patient",
        "description": "Register a new patient into Bahmni/OpenMRS EHR system and generate a hospital UHID identifier.",
        "api": {
            "url": "https://zyphralabs.in/api/sarvam/tools?name=bahmni_register_patient",
            "method": "POST",
            "headers": {"Content-Type": "application/json"},
            "timeout_seconds": 5.0
        },
        "parameters": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Full name of the patient."
                },
                "phone": {
                    "type": "string",
                    "description": "Patient 10-digit mobile number."
                },
                "gender": {
                    "type": "string",
                    "description": "Gender ('M', 'F', 'O')."
                },
                "age": {
                    "type": "integer",
                    "description": "Age in years."
                }
            },
            "required": ["name"]
        }
    },
    {
        "name": "bahmni_get_lab_reports",
        "description": "Fetch diagnostic lab reports and clinical test observations for a patient from Bahmni/OpenMRS EHR.",
        "api": {
            "url": "https://zyphralabs.in/api/sarvam/tools?name=bahmni_get_lab_reports",
            "method": "POST",
            "headers": {"Content-Type": "application/json"},
            "timeout_seconds": 4.0
        },
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Patient's UHID, phone number, or name."
                }
            },
            "required": ["query"]
        }
    },
    {
        "name": "check_availability_of_slots",
        "description": "Queries Bahmni Hospital EHR to check available OPD slots for doctor on a given date.",
        "api": {
            "url": "https://zyphralabs.in/api/sarvam/tools?name=check_availability_of_slots",
            "method": "POST",
            "headers": {"Content-Type": "application/json"},
            "timeout_seconds": 4.0
        },
        "parameters": {
            "type": "object",
            "properties": {
                "doctor_name": {
                    "type": "string",
                    "description": "The exact name of the doctor (e.g. 'Dr. Srinivas Kishore', 'Dr. Amjad Khan')"
                },
                "date": {
                    "type": "string",
                    "description": "Date in YYYY-MM-DD format (e.g. '2026-08-28')"
                },
                "time": {
                    "type": "string",
                    "description": "Requested time in 24-hour HH:MM format (e.g. '10:30', '16:00')"
                }
            },
            "required": ["doctor_name", "date"]
        }
    },
    {
        "name": "book_appointment",
        "description": "Books a confirmed OPD appointment in Bahmni EHR and generates an OPD token.",
        "api": {
            "url": "https://zyphralabs.in/api/sarvam/tools?name=book_appointment",
            "method": "POST",
            "headers": {"Content-Type": "application/json"},
            "timeout_seconds": 4.0
        },
        "parameters": {
            "type": "object",
            "properties": {
                "doctor_name": {
                    "type": "string",
                    "description": "Name of the doctor (e.g. 'Dr. Srinivas Kishore')"
                },
                "customer_name": {
                    "type": "string",
                    "description": "The patient's real spoken full name"
                },
                "start_time": {
                    "type": "string",
                    "description": "ISO 8601 datetime format (e.g. '2026-08-28T11:00:00+05:30')"
                },
                "customer_phone": {
                    "type": "string",
                    "description": "Patient 10-digit phone number"
                },
                "reason": {
                    "type": "string",
                    "description": "Reason for consultation (e.g. 'ENT Consultation')"
                }
            },
            "required": ["doctor_name", "customer_name", "start_time"]
        }
    },
    {
        "name": "find_appointment",
        "description": "Searches Bahmni Hospital EHR for existing patient appointments using their UHID or phone number.",
        "api": {
            "url": "https://zyphralabs.in/api/sarvam/tools?name=find_appointment",
            "method": "GET",
            "headers": {"Content-Type": "application/json"},
            "timeout_seconds": 4.0
        },
        "parameters": {
            "type": "object",
            "properties": {
                "phone": {
                    "type": "string",
                    "description": "Patient 10-digit phone number or UHID"
                },
                "patient_name": {
                    "type": "string",
                    "description": "Patient full name if known"
                },
                "original_date": {
                    "type": "string",
                    "description": "Date of existing appointment (YYYY-MM-DD)"
                }
            },
            "required": []
        }
    },
    {
        "name": "reschedule_appointment",
        "description": "Updates an existing appointment in Bahmni EHR with a new date and time.",
        "api": {
            "url": "https://zyphralabs.in/api/sarvam/tools?name=reschedule_appointment",
            "method": "PATCH",
            "headers": {"Content-Type": "application/json"},
            "timeout_seconds": 4.0
        },
        "parameters": {
            "type": "object",
            "properties": {
                "new_start_time": {
                    "type": "string",
                    "description": "New ISO 8601 datetime (e.g. '2026-08-28T16:00:00+05:30')"
                },
                "doctor_name": {
                    "type": "string",
                    "description": "Doctor name"
                }
            },
            "required": ["new_start_time"]
        }
    },
    {
        "name": "cancel_appointment",
        "description": "Cancels the appointment in Bahmni EHR and releases the OPD slot.",
        "api": {
            "url": "https://zyphralabs.in/api/sarvam/tools?name=cancel_appointment",
            "method": "DELETE",
            "headers": {"Content-Type": "application/json"},
            "timeout_seconds": 4.0
        },
        "parameters": {
            "type": "object",
            "properties": {
                "confirmed": {
                    "type": "boolean",
                    "description": "Set to true after verbal confirmation"
                }
            },
            "required": ["confirmed"]
        }
    },
    {
        "name": "add_to_waitlist",
        "description": "Adds patient to priority doctor waitlist in Bahmni EHR when slots are full.",
        "api": {
            "url": "https://zyphralabs.in/api/sarvam/tools?name=add_to_waitlist",
            "method": "POST",
            "headers": {"Content-Type": "application/json"},
            "timeout_seconds": 4.0
        },
        "parameters": {
            "type": "object",
            "properties": {
                "patient_name": {
                    "type": "string",
                    "description": "Patient full name"
                }
            },
            "required": ["patient_name"]
        }
    },
    {
        "name": "call_transfer",
        "description": "Transfers call to front desk hospital human receptionist.",
        "api": {
            "url": "https://zyphralabs.in/api/sarvam/tools?name=call_transfer",
            "method": "POST",
            "headers": {"Content-Type": "application/json"},
            "timeout_seconds": 4.0
        },
        "parameters": {
            "type": "object",
            "properties": {},
            "required": []
        }
    },
    {
        "name": "end_call",
        "description": "Hangs up the phone call gracefully.",
        "api": {
            "url": "https://zyphralabs.in/api/sarvam/tools?name=end_call",
            "method": "POST",
            "headers": {"Content-Type": "application/json"},
            "timeout_seconds": 2.0
        },
        "parameters": {
            "type": "object",
            "properties": {},
            "required": []
        }
    }
]


def sync_aig_agent():
    print("[1/2] Fetching all agents from Supabase...")
    res = supabase.table("agents").select("*").execute()
    agents = res.data or []
    print(f"Found {len(agents)} agents in DB.")

    for ag in agents:
        aid = ag.get("id")
        name = ag.get("name") or "Unnamed Agent"
        print(f"Updating agent '{name}' ({aid})...")

        meta = ag.get("metadata") or {}
        meta["custom_tools"] = AIG_TOOLS

        up_res = supabase.table("agents").update({
            "system_prompt": AIG_PROMPT,
            "metadata": meta
        }).eq("id", aid).execute()

        print(f"[OK] Updated agent '{name}' ({aid}) with Bahmni OpenMRS tools & New/Revisiting intake prompt!")


if __name__ == "__main__":
    sync_aig_agent()
