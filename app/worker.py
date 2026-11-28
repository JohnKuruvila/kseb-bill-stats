import time

from sqlalchemy.orm import Session

from app.config import settings
from app.db import SessionLocal
from app.models import Customer
from app.services.auth import purge_customer
from app.services.billing import DocumentImportError, sync_customer_from_kseb
from app.services.jobs import claim_next_job, mark_job_complete, mark_job_failed
from app.storage import StorageService, get_storage_service


def process_next_job(db: Session, storage: StorageService, worker_name: str) -> bool:
    job = claim_next_job(db, worker_name)
    if job is None:
        return False

    try:
        # Keep the job claim when the account or PDF operation rolls back.
        with db.begin_nested():
            customer = db.get(Customer, job.customer_id)
            if customer is None:
                raise ValueError("Customer no longer exists.")
            if job.kind == "delete_customer":
                purge_customer(db, customer, storage)
            elif job.kind == "sync_customer":
                try:
                    sync_customer_from_kseb(db, customer=customer, storage=storage)
                except DocumentImportError as exc:
                    # Retain the failed PDF so it can be diagnosed and retried.
                    mark_job_failed(job, str(exc))
                else:
                    mark_job_complete(job)
            else:
                raise ValueError(f"Unsupported job kind: {job.kind}")
    except Exception as exc:
        mark_job_failed(job, str(exc))
    db.commit()
    return True


def run_forever() -> None:
    storage = get_storage_service()
    while True:
        with SessionLocal() as db:
            processed = process_next_job(db, storage, settings.worker_name)
        if not processed:
            time.sleep(settings.worker_poll_seconds)


if __name__ == "__main__":
    run_forever()
