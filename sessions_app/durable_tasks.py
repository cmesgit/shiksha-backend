"""Celery tasks for durable private transfers (RC-019).

Thin wrappers: every decision lives in ``collaboration.transfers`` and
``collaboration.scanning``. Re-exported from ``sessions_app.tasks`` so
``autodiscover_tasks()`` registers them.
"""
from celery import shared_task


@shared_task(name="sessions_app.scan_durable_transfer",
             soft_time_limit=15 * 60, time_limit=16 * 60, ignore_result=True)
def scan_durable_transfer(transfer_id):
    from .collaboration import scanning
    return scanning.process(transfer_id)


@shared_task(name="sessions_app.purge_durable_transfer", ignore_result=True)
def purge_durable_transfer(transfer_id):
    from .collaboration import transfers
    return transfers.purge_storage(transfer_id)


@shared_task(name="sessions_app.sweep_durable_transfers", ignore_result=True)
def sweep_durable_transfers():
    from .collaboration import transfers
    done = transfers.sweep_durable()
    for transfer_id in done["rescan"]:
        scan_durable_transfer.delay(transfer_id)
    return {k: (len(v) if isinstance(v, list) else v) for k, v in done.items()}
