from datetime import date
from pathlib import Path

from sqlalchemy import select

from app.db import SessionLocal, utcnow
from app.models import AuditEvent, BillDocument, Customer, Job, PushSubscription
from app.services.jobs import enqueue_job


def _mock_sync_customer_from_kseb(db, *, customer, storage):
    customer.last_synced_at = None
    return None, None, True


def _mock_parse_pdf_bytes(filename, content):
    from app.services.parser_service import ParsedBill

    return ParsedBill(
        record_key="record-1",
        record_id="record-1",
        bill_number="123",
        bill_date=date(2025, 3, 1),
        due_date=date(2025, 3, 10),
        total_amount=1234.0,
        metrics={
            "units_imported": 320,
            "units_exported": 40,
            "solar_generation_kwh": 110,
            "normal_import": 320,
            "normal_export": 40,
        },
    )


def _mock_parse_pdf_bytes_mixed(filename, content):
    if b"broken" in content:
        raise ValueError("Bill date could not be parsed.")
    return _mock_parse_pdf_bytes(filename, content)


def _clear_login_rate_events():
    with SessionLocal() as db:
        db.query(AuditEvent).delete()
        db.commit()


def test_login_creates_private_session(client, monkeypatch):
    monkeypatch.setattr("app.services.auth.sync_customer_from_kseb", _mock_sync_customer_from_kseb)

    response = client.post(
        "/api/session",
        json={"consumer_number": "1234567890", "mobile_number": "9876543210"},
    )

    assert response.status_code == 200
    assert response.json()["customer_id"]
    assert "kseb_session" in response.cookies


def test_upload_creates_bill_and_dashboard_data(client, monkeypatch):
    monkeypatch.setattr("app.services.auth.sync_customer_from_kseb", _mock_sync_customer_from_kseb)
    monkeypatch.setattr("app.services.billing.parse_pdf_bytes", _mock_parse_pdf_bytes)

    login = client.post(
        "/api/session",
        json={"consumer_number": "222233334444", "mobile_number": "9999988888"},
    )
    assert login.status_code == 200

    upload = client.post(
        "/api/uploads",
        files=[("files", ("bill.pdf", b"%PDF-1.4 fake", "application/pdf"))],
    )
    assert upload.status_code == 200
    assert upload.json()["uploads"][0]["parser_status"] == "parsed"

    dashboard = client.get("/api/dashboard")
    assert dashboard.status_code == 200
    body = dashboard.json()
    assert body["totals"]["bill_count"] == 1
    assert body["trend"][0]["total_amount"] == 1234.0
    assert body["trend"][0]["amount_due"] == 1234.0
    assert body["trend"][0]["document_id"] == upload.json()["uploads"][0]["document_id"]


def test_account_export_and_delete(client, monkeypatch):
    from app.main import storage

    monkeypatch.setattr("app.services.auth.sync_customer_from_kseb", _mock_sync_customer_from_kseb)
    monkeypatch.setattr("app.services.billing.parse_pdf_bytes", _mock_parse_pdf_bytes)

    login = client.post(
        "/api/session",
        json={"consumer_number": "111122223333", "mobile_number": "9999977777"},
    )
    assert login.status_code == 200

    upload = client.post(
        "/api/uploads",
        files=[("files", ("bill.pdf", b"%PDF-1.4 fake", "application/pdf"))],
    )
    assert upload.status_code == 200

    exported = client.get("/api/account/export")
    assert exported.status_code == 200
    payload = exported.json()
    assert payload["customer"]["masked_consumer_number"].endswith("3333")
    assert len(payload["documents"]) == 1
    document_id = payload["documents"][0]["document_id"]

    download = client.get(f"/api/documents/{document_id}")
    assert download.status_code == 200
    assert download.content.startswith(b"%PDF")

    with SessionLocal() as db:
        document = db.get(BillDocument, document_id)
        storage_key = document.storage_key
        job = enqueue_job(db, kind="sync_customer", customer=document.customer)
        db.flush()
        job_id = job.id
        db.commit()

    untracked_file = (storage.root / storage_key).with_name("untracked.pdf")
    untracked_file.write_bytes(download.content)

    deleted = client.delete("/api/account")
    assert deleted.status_code == 200
    assert not (storage.root / storage_key).exists()
    assert not untracked_file.exists()
    with SessionLocal() as db:
        assert db.get(Job, job_id) is None

    after_delete = client.get("/api/me")
    assert after_delete.status_code == 401


def test_failed_pdf_deletion_leaves_account_closed_and_retries(client, monkeypatch):
    from app.main import storage
    from app.worker import process_next_job

    _clear_login_rate_events()
    monkeypatch.setattr("app.services.auth.sync_customer_from_kseb", _mock_sync_customer_from_kseb)
    monkeypatch.setattr("app.services.billing.parse_pdf_bytes", _mock_parse_pdf_bytes)
    credentials = {"consumer_number": "444455556666", "mobile_number": "9999944444"}
    login = client.post("/api/session", json=credentials)
    customer_id = login.json()["customer_id"]
    upload = client.post(
        "/api/uploads",
        files=[("files", ("bill.pdf", b"%PDF-1.4 fake", "application/pdf"))],
    )
    document_id = upload.json()["uploads"][0]["document_id"]

    def fail_delete(_):
        raise OSError("Storage temporarily unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(storage, "delete_customer_documents", fail_delete)
        assert client.delete("/api/account").status_code == 202
        with SessionLocal() as db:
            assert process_next_job(db, storage, "test-worker")
            deletion = db.scalar(select(Job).where(Job.customer_id == customer_id, Job.kind == "delete_customer"))
            assert deletion.status == "pending"
            assert deletion.attempts == 1
            deletion.run_after = utcnow()
            db.commit()
    assert client.get(f"/api/documents/{document_id}").status_code == 401
    assert client.post("/api/session", json=credentials).status_code == 409

    with SessionLocal() as db:
        assert db.get(Customer, customer_id).is_active is False
        storage_key = db.get(BillDocument, document_id).storage_key
        assert (storage.root / storage_key).is_file()
        assert process_next_job(db, storage, "test-worker")
        assert db.get(Customer, customer_id) is None
        assert not (storage.root / storage_key).exists()


def test_sync_reports_new_bill_and_unchanged_bill(client, monkeypatch):
    from app.services.kseb_service import KsebError

    _clear_login_rate_events()
    monkeypatch.setattr("app.services.auth.sync_customer_from_kseb", _mock_sync_customer_from_kseb)
    monkeypatch.setattr("app.services.billing.parse_pdf_bytes", _mock_parse_pdf_bytes)
    content = iter([b"%PDF-1.4 first copy", b"%PDF-1.4 different copy of same bill"])

    def fetch_bill(*_):
        try:
            return "bill.pdf", next(content)
        except StopIteration:
            raise KsebError("KSEB temporarily unavailable")

    monkeypatch.setattr("app.services.billing.fetch_latest_bill_pdf", fetch_bill)
    login = client.post(
        "/api/session",
        json={"consumer_number": "111100004444", "mobile_number": "9999966666"},
    )
    assert login.status_code == 200
    first = client.post("/api/sync")
    assert first.status_code == 200
    assert first.json()["result"] == "new_bill"
    second = client.post("/api/sync")
    assert second.status_code == 200
    assert second.json()["result"] == "up_to_date"
    assert second.json()["last_synced_at"]
    assert client.post("/api/sync").status_code == 502
    assert client.get("/api/status").json()["last_synced_at"].rstrip("Z") == second.json()["last_synced_at"].rstrip("Z")
    assert client.get("/api/dashboard").json()["totals"]["bill_count"] == 1


def test_rejects_cross_origin_state_change(client, monkeypatch):
    monkeypatch.setattr("app.services.auth.sync_customer_from_kseb", _mock_sync_customer_from_kseb)

    response = client.post(
        "/api/session",
        headers={"origin": "https://evil.example"},
        json={"consumer_number": "12345678", "mobile_number": "9999988888"},
    )

    assert response.status_code == 403


def test_upload_accepts_multiple_pdfs(client, monkeypatch):
    monkeypatch.setattr("app.services.auth.sync_customer_from_kseb", _mock_sync_customer_from_kseb)
    monkeypatch.setattr("app.services.billing.parse_pdf_bytes", _mock_parse_pdf_bytes)

    login = client.post(
        "/api/session",
        json={"consumer_number": "123443211234", "mobile_number": "9999966666"},
    )
    assert login.status_code == 200

    upload = client.post(
        "/api/uploads",
        files=[
            ("files", ("bill-1.pdf", b"%PDF-1.4 fake one", "application/pdf")),
            ("files", ("bill-2.pdf", b"%PDF-1.4 fake two", "application/pdf")),
        ],
    )
    assert upload.status_code == 200
    body = upload.json()
    assert len(body["uploads"]) == 2
    assert {item["filename"] for item in body["uploads"]} == {"bill-1.pdf", "bill-2.pdf"}


def test_upload_persists_failed_parse_result(client, monkeypatch):
    monkeypatch.setattr("app.services.auth.sync_customer_from_kseb", _mock_sync_customer_from_kseb)
    monkeypatch.setattr("app.services.billing.parse_pdf_bytes", _mock_parse_pdf_bytes_mixed)

    login = client.post(
        "/api/session",
        json={"consumer_number": "555566667777", "mobile_number": "9999955555"},
    )
    assert login.status_code == 200

    upload = client.post(
        "/api/uploads",
        files=[("files", ("broken.pdf", b"%PDF-1.4 broken", "application/pdf"))],
    )
    assert upload.status_code == 200
    body = upload.json()
    assert body["uploads"][0]["parser_status"] == "failed"
    assert body["uploads"][0]["document_id"]
    assert body["uploads"][0]["error_message"] == "Bill date could not be parsed."

    exported = client.get("/api/account/export")
    assert exported.status_code == 200
    assert exported.json()["documents"][0]["parser_status"] == "failed"


def test_upload_allows_partial_success_when_one_pdf_fails(client, monkeypatch):
    monkeypatch.setattr("app.services.auth.sync_customer_from_kseb", _mock_sync_customer_from_kseb)
    monkeypatch.setattr("app.services.billing.parse_pdf_bytes", _mock_parse_pdf_bytes_mixed)

    login = client.post(
        "/api/session",
        json={"consumer_number": "999900001111", "mobile_number": "9999944444"},
    )
    assert login.status_code == 200

    upload = client.post(
        "/api/uploads",
        files=[
            ("files", ("bill-1.pdf", b"%PDF-1.4 fake one", "application/pdf")),
            ("files", ("broken.pdf", b"%PDF-1.4 broken", "application/pdf")),
        ],
    )
    assert upload.status_code == 200
    body = upload.json()
    assert len(body["uploads"]) == 2
    assert {item["parser_status"] for item in body["uploads"]} == {"parsed", "failed"}

    dashboard = client.get("/api/dashboard")
    assert dashboard.status_code == 200
    assert dashboard.json()["totals"]["bill_count"] == 1


def test_login_rate_limit_returns_429(client, monkeypatch):
    monkeypatch.setattr("app.services.auth.sync_customer_from_kseb", _mock_sync_customer_from_kseb)
    _clear_login_rate_events()

    payload = {"consumer_number": "123456789999", "mobile_number": "9999933333"}
    for _ in range(10):
        response = client.post("/api/session", json=payload)
        assert response.status_code == 200
        client.delete("/api/session")

    blocked = client.post("/api/session", json=payload)
    assert blocked.status_code == 429
    assert "Too many attempts" in blocked.json()["detail"]


def test_download_returns_404_when_storage_content_missing(client, monkeypatch):
    monkeypatch.setattr("app.services.auth.sync_customer_from_kseb", _mock_sync_customer_from_kseb)
    monkeypatch.setattr("app.services.billing.parse_pdf_bytes", _mock_parse_pdf_bytes)
    _clear_login_rate_events()

    login = client.post(
        "/api/session",
        json={"consumer_number": "121212121212", "mobile_number": "9999911111"},
    )
    assert login.status_code == 200
    customer_id = login.json()["customer_id"]

    upload = client.post(
        "/api/uploads",
        files=[("files", ("bill.pdf", b"%PDF-1.4 fake", "application/pdf"))],
    )
    assert upload.status_code == 200

    exported = client.get("/api/account/export")
    assert exported.status_code == 200
    document_id = exported.json()["documents"][0]["document_id"]

    with SessionLocal() as db:
        customer = db.get(Customer, customer_id)
        document = customer.documents[0]
        from app.config import settings

        target = Path(settings.local_storage_root) / document.storage_key
        target.unlink()

    download = client.get(f"/api/documents/{document_id}")
    assert download.status_code == 404
    assert "not found" in download.json()["detail"].lower()


def test_push_runtime_errors_do_not_break_upload(client, monkeypatch):
    monkeypatch.setattr("app.services.auth.sync_customer_from_kseb", _mock_sync_customer_from_kseb)
    monkeypatch.setattr("app.services.billing.parse_pdf_bytes", _mock_parse_pdf_bytes)
    monkeypatch.setattr("app.services.notifications.push_enabled", lambda: True)
    monkeypatch.setattr("app.services.notifications.webpush", lambda **kwargs: (_ for _ in ()).throw(RuntimeError("boom")))
    _clear_login_rate_events()

    login = client.post(
        "/api/session",
        json={"consumer_number": "343434343434", "mobile_number": "9999922222"},
    )
    assert login.status_code == 200
    me = client.get("/api/me")
    assert me.status_code == 200
    customer_id = me.json()["customer_id"]

    with SessionLocal() as db:
        customer = db.get(Customer, customer_id)
        db.add(
            PushSubscription(
                customer_id=customer.id,
                endpoint="https://push.example/1",
                p256dh="k1",
                auth="a1",
                is_active=True,
            )
        )
        db.commit()

    upload = client.post(
        "/api/uploads",
        files=[("files", ("bill.pdf", b"%PDF-1.4 fake", "application/pdf"))],
    )
    assert upload.status_code == 200
    assert upload.json()["uploads"][0]["parser_status"] == "parsed"
