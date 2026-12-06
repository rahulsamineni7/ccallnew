import asyncio
import base64
from types import SimpleNamespace
from unittest.mock import MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import doc_matcher
from backend.sarvam_doc_engine import VALID_DOC_TYPES, structure_blocks_with_llm
from dependencies import get_current_user
from routes import docs_api


def test_phone_and_email_normalization():
    assert doc_matcher.normalize_phone_last10("+91 98765-43210") == "9876543210"
    assert doc_matcher.normalize_phone_last10("09876543210") == "9876543210"
    assert doc_matcher.normalize_email("Ajay Kumar <Ajay.K@Example.COM>") == "ajay.k@example.com"
    assert doc_matcher._name_similarity("Ajay", "Ajay Kumar") >= 0.85


def test_agentic_matcher_matches_phone_email_and_name(monkeypatch):
    leads = [
        {
            "id": "lead-1",
            "patient_name": "Ajay Kumar",
            "phone": "+919876543210",
            "appointment_at": "2099-05-01T10:30:00+05:30",
            "source_uid": "cal-ev-1",
            "source": "gcal",
            "status": "scheduled",
            "context_json": {"doctor_name": "Dr. Lakshmi Konduru", "email": "ajay@example.com"},
        },
        {
            "id": "lead-2",
            "patient_name": "Priya Reddy",
            "phone": "+919123456789",
            "appointment_at": "2099-05-02T11:00:00+05:30",
            "source_uid": "cal-ev-2",
            "source": "gcal",
            "status": "scheduled",
            "context_json": {"doctor_name": "Dr. Lakshmi Konduru"},
        },
    ]

    class FakeQuery:
        def select(self, *a, **kw):
            return self
        def eq(self, *a, **kw):
            return self
        def order(self, *a, **kw):
            return self
        def limit(self, *a, **kw):
            return self
        def execute(self):
            return SimpleNamespace(data=leads)

    fake_sb = MagicMock()
    fake_sb.table.return_value = FakeQuery()
    monkeypatch.setattr(doc_matcher, "supabase", fake_sb)

    # Match by phone
    m_phone = asyncio.run(
        doc_matcher.match_document_to_appointment(user_id="u1", patient_phone="09876543210")
    )
    assert m_phone["matched"] is True
    assert m_phone["matched_via"] == "phone"
    assert m_phone["calendar_event_id"] == "cal-ev-1"

    # Match by email
    m_email = asyncio.run(
        doc_matcher.match_document_to_appointment(user_id="u1", patient_email="AJAY@example.com")
    )
    assert m_email["matched"] is True
    assert m_email["matched_via"] == "email"
    assert m_email["lead_id"] == "lead-1"

    # Match by fuzzy name
    m_name = asyncio.run(
        doc_matcher.match_document_to_appointment(user_id="u1", patient_name="Priya")
    )
    assert m_name["matched"] is True
    assert m_name["matched_via"] == "name"
    assert m_name["lead_id"] == "lead-2"


def test_structure_blocks_respects_doc_type_hint_without_llm(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    pages = [
        {
            "page_num": 1,
            "blocks": [
                {"block_id": "p1-b1", "text": "Tab Paracetamol 650mg BD", "bbox_norm": [0.1, 0.2, 0.5, 0.25], "confidence": 0.91}
            ],
        }
    ]
    res = asyncio.run(structure_blocks_with_llm(pages, doc_type_hint="prescription"))
    assert res["doc_type"] == "prescription"
    assert res["fields"][0]["boxes"][0]["page"] == 1
    assert "bill_invoice" in VALID_DOC_TYPES
    assert "id_insurance" in VALID_DOC_TYPES


def test_docs_api_summary_verify_and_email_webhook(monkeypatch):
    app = FastAPI()
    app.include_router(docs_api.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="clinic-user-1")

    stored_rows = [
        {
            "id": "doc-1",
            "user_id": "clinic-user-1",
            "patient_name": "Ajay Kumar",
            "patient_phone": "+919876543210",
            "doctor_name": "Dr. Lakshmi Konduru",
            "source_channel": "whatsapp",
            "doc_type": "prescription",
            "page_count": 2,
            "clinical_brief": "Paracetamol 650mg for 5 days",
            "critical_flag": False,
            "confidence_score": 0.92,
            "validation_status": "pending_doctor",
            "calendar_event_id": "cal-ev-1",
            "calendar_id": "primary",
            "magic_token": "tok-1",
            "extracted_json": {
                "handwritten_notes": "SOS for fever",
                "agentic_match": {"matched": True, "lead_id": "lead-1", "matched_via": "phone"},
                "fields": [],
            },
            "created_at": "2026-12-06T10:00:00Z",
        }
    ]
    inserted_rows = []
    updated_payloads = []

    class FakeTable:
        def __init__(self, name):
            self.name = name
            self._single = False
            self._op = "select"
            self._payload = None

        def select(self, *a, **kw):
            self._op = "select"
            return self
        def eq(self, *a, **kw):
            return self
        def order(self, *a, **kw):
            return self
        def limit(self, *a, **kw):
            return self
        def single(self):
            self._single = True
            return self
        def insert(self, payload):
            self._op = "insert"
            self._payload = payload
            inserted_rows.append(payload)
            return self
        def update(self, payload):
            self._op = "update"
            self._payload = payload
            updated_payloads.append(payload)
            return self
        def execute(self):
            if self._op in ("insert", "update"):
                return SimpleNamespace(data=[self._payload])
            return SimpleNamespace(data=stored_rows[0] if self._single else stored_rows)

    fake_sb = MagicMock()
    fake_sb.table.side_effect = lambda name: FakeTable(name)
    monkeypatch.setattr(docs_api, "supabase", fake_sb)
    monkeypatch.setattr(docs_api, "_resolve_default_clinic_user_id", lambda: "clinic-user-1")
    monkeypatch.setattr(docs_api, "attach_doc_summary_to_lead", lambda **kw: True)

    async def fake_run_job(**kw):
        return None

    monkeypatch.setattr(docs_api, "_run_doc_job", fake_run_job)

    client = TestClient(app)

    # 1. Appointments summary endpoint
    r_sum = client.get("/api/docs/appointments-summary")
    assert r_sum.status_code == 200
    body_sum = r_sum.json()
    assert "cal-ev-1" in body_sum["by_event"]
    assert "9876543210" in body_sum["by_phone10"]
    assert "lead-1" in body_sum["by_lead"]

    # 2. Verify endpoint allows validating doc_type & handwritten notes
    r_ver = client.post(
        "/api/docs/doc-1/verify",
        json={
            "doc_type": "bill_invoice",
            "handwritten_notes": "Paid Rs 650 cash",
            "critical_flag": True,
            "sync_calendar": False,
        },
    )
    assert r_ver.status_code == 200
    assert r_ver.json()["doc_type"] == "bill_invoice"
    assert updated_payloads[-1]["doc_type"] == "bill_invoice"
    assert updated_payloads[-1]["critical_flag"] is True

    # 3. Email webhook ingests attachment
    sample_b64 = base64.b64encode(b"%PDF-1.4 fake").decode("ascii")
    r_email = client.post(
        "/api/webhooks/email-doc",
        json={
            "from": "Ajay Kumar <ajay@example.com>",
            "subject": "Previous bill +91 9876543210",
            "attachments": [
                {"filename": "bill.pdf", "content_type": "application/pdf", "content_base64": sample_b64}
            ],
        },
    )
    assert r_email.status_code == 200
    assert r_email.json()["queued"] == 1
    assert inserted_rows[-1]["source_channel"] == "email"
    assert inserted_rows[-1]["patient_phone"] == "+919876543210"


def test_agentic_matcher_searches_daily_tables(monkeypatch):
    """When only a name or phone is on a prescription/bill, resolve person across daily Supabase tables (no EHR)."""
    table_data = {
        "follow_up_leads": [],
        "patient_documents": [],
        "scheduled_calls": [
            {
                "phone": "+919988776655",
                "trigger_at": "2026-12-06T09:00:00Z",
                "cal_booking_uid": "cal-sched-99",
                "context_json": {"patient_name": "Kiran Rao", "doctor_name": "Dr. Lakshmi Konduru"},
            }
        ],
        "concierge_tracks": [
            {
                "patient_name": "Meena Iyer",
                "patient_phone": "+919112233445",
                "doctor_name": "Dr. Lakshmi Konduru",
                "visit_date": "2026-12-04",
                "followup_appointment_id": "cal-conc-44",
            }
        ],
        "waitlist_entries": [],
        "calls": [
            {
                "direction": "inbound",
                "from_number": "+919000112233",
                "to_number": "+918065491422",
                "metadata": {"patient_name": "Suresh Babu"},
                "created_at": "2026-12-05T15:00:00Z",
            }
        ],
    }

    class FakeTable:
        def __init__(self, name):
            self.name = name
        def select(self, *a, **kw):
            return self
        def eq(self, *a, **kw):
            return self
        def order(self, *a, **kw):
            return self
        def limit(self, *a, **kw):
            return self
        def execute(self):
            return SimpleNamespace(data=table_data.get(self.name, []))

    fake_sb = MagicMock()
    fake_sb.table.side_effect = lambda name: FakeTable(name)
    monkeypatch.setattr(doc_matcher, "supabase", fake_sb)

    # 1. Name from scheduled_calls resolves phone & calendar event
    m_sched = asyncio.run(doc_matcher.match_document_to_appointment(user_id="u1", patient_name="Kiran"))
    assert m_sched["matched"] is True
    assert m_sched["matched_via"] == "scheduled_calls_name"
    assert m_sched["patient_phone"] == "+919988776655"
    assert m_sched["calendar_event_id"] == "cal-sched-99"

    # 2. Name from concierge_tracks resolves phone
    m_conc = asyncio.run(doc_matcher.match_document_to_appointment(user_id="u1", patient_name="Meena Iyer"))
    assert m_conc["matched"] is True
    assert m_conc["matched_via"] == "concierge_tracks_name"
    assert m_conc["patient_phone"] == "+919112233445"

    # 3. Name from daily calls log resolves phone
    m_calls = asyncio.run(doc_matcher.match_document_to_appointment(user_id="u1", patient_name="Suresh"))
    assert m_calls["matched"] is True
    assert m_calls["matched_via"] == "calls_name"
    assert m_calls["patient_phone"] == "+919000112233"

    # 4. Unknown name not in Supabase daily tables should NOT fall back to mock Bahmni EHR
    m_none = asyncio.run(doc_matcher.match_document_to_appointment(user_id="u1", patient_name="Rajesh Sharma"))
    assert m_none["matched"] is False


def test_gmail_status_connect_and_sync(monkeypatch):
    from backend import gmail_doc_sync

    app = FastAPI()
    app.include_router(docs_api.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="clinic-user-1")

    inserted = []

    class FakeTable:
        def select(self, *a, **kw):
            return self
        def eq(self, *a, **kw):
            return self
        def order(self, *a, **kw):
            return self
        def limit(self, *a, **kw):
            return self
        def insert(self, payload):
            inserted.append(payload)
            return self
        def execute(self):
            return SimpleNamespace(data=[])

    fake_sb = MagicMock()
    fake_sb.table.return_value = FakeTable()
    monkeypatch.setattr(docs_api, "supabase", fake_sb)
    monkeypatch.setattr(gmail_doc_sync, "supabase", fake_sb)
    monkeypatch.setenv("DISABLE_EMAIL_POLLER", "1")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id")

    async def fake_status(uid):
        return {
            "google_connected": True,
            "gmail_scope_granted": True,
            "email_address": "clinic@example.com",
            "imap_configured": False,
        }

    async def fake_sync(*, user_id, queue_fn, days_back=7, max_messages=15):
        did = queue_fn(
            clinic_user_id=user_id,
            file_bytes=b"%PDF-1.4 rx",
            filename="ajay_rx.pdf",
            mime_type="application/pdf",
            source_channel="email",
            patient_name="Ajay Kumar",
            patient_phone="+919876543210",
            sender_email="ajay@example.com",
            email_message_id="gmail-msg-123",
        )
        return {
            "ok": True,
            "needs_reauth": False,
            "email_address": "clinic@example.com",
            "scanned_messages": 1,
            "skipped_duplicates": 0,
            "queued": 1,
            "doc_ids": [did],
        }

    async def fake_run_job(**kw):
        return None

    monkeypatch.setattr(docs_api, "get_email_intake_status", fake_status)
    monkeypatch.setattr(docs_api, "sync_gmail_documents_for_user", fake_sync)
    monkeypatch.setattr(docs_api, "_run_doc_job", fake_run_job)

    client = TestClient(app)

    r_st = client.get("/api/docs/email/status")
    assert r_st.status_code == 200
    assert r_st.json()["email_address"] == "clinic@example.com"
    assert "gmail.readonly" in r_st.json()["connect_url"]

    r_conn = client.get("/api/docs/email/connect")
    assert r_conn.status_code == 200
    assert "gmail.readonly" in r_conn.json()["url"]

    r_sync = client.post("/api/docs/email/sync")
    assert r_sync.status_code == 200
    assert r_sync.json()["queued"] == 1
    assert inserted[-1]["source_channel"] == "email"
    assert inserted[-1]["s3_key"] == inserted[-1]["storage_key"]
    assert inserted[-1]["extracted_json"]["email_message_id"] == "gmail-msg-123"


