"""Stable identity shared by dispatch, native events and cancellation."""
import hashlib

HOST = "cloud.invalid"
WAIT = "cloud_wait"
REVIEW = "cloud_review"
ACTIVE = "cloud_active"
RESERVED = (WAIT, REVIEW, ACTIVE)


def queue_key(item):
    """Stable even when the file has moved or a worker has restarted."""
    identity = f"bambuddy-v1/{item.id}/{item.created_at.isoformat()}"
    return hashlib.sha256(identity.encode()).hexdigest()


def task_tag(item):
    return "bb-" + queue_key(item)[:32]


def matches_active(item, observed):
    return item.waiting_reason == ACTIVE and item.started_at is not None and observed == task_tag(item)
