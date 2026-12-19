"""Audit trail (M2-S4, AD-6): `record()` adds an AuditLog row to the current
DB session WITHOUT committing, so it is saved by the same commit as the change
it describes. If that commit fails (and is rolled back), neither persists.
Call it after the change is staged and before `db.session.commit()`; for a new
row, `db.session.flush()` first so its id is known.

`details` must never carry secrets or biometric data. As a safety net, any key
whose name contains password, token, secret, image, encoding, embedding,
data_key or fernet is dropped (at any nesting depth) before the row is written.

Rows are append-only: nothing in the app updates or deletes them. Retention or
purging is an operations decision, out of scope here.
"""
import json
import logging

from flask import has_request_context, request

logger = logging.getLogger(__name__)

# Substrings of detail keys that are never stored (case-insensitive).
FORBIDDEN_KEY_PARTS = ('password', 'token', 'secret', 'image', 'encoding', 'embedding', 'data_key', 'fernet')
MAX_STR_LEN = 500       # longest single string value kept in details
MAX_ACTION_LEN = 64
MAX_TARGET_TYPE_LEN = 32
MAX_IP_LEN = 45


def _is_forbidden(key):
    lowered = str(key).lower()
    return any(part in lowered for part in FORBIDDEN_KEY_PARTS)


def _clean(value):
    """Drop forbidden keys recursively and trim long strings."""
    if isinstance(value, dict):
        return {str(k): _clean(v) for k, v in value.items() if not _is_forbidden(k)}
    if isinstance(value, (list, tuple, set)):
        return [_clean(v) for v in value]
    if isinstance(value, str):
        return value[:MAX_STR_LEN]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)[:MAX_STR_LEN]


def _request_actor_and_ip():
    """(actor_id, ip) from the request context; (None, None) outside a request (e.g. the CLI)."""
    if not has_request_context():
        return None, None
    actor_id = None
    try:
        from flask_login import current_user
        if current_user and current_user.is_authenticated:
            actor_id = current_user.id
    except Exception:  # no login manager / user loader failure: record without an actor
        actor_id = None
    ip = (request.remote_addr or '')[:MAX_IP_LEN] or None
    return actor_id, ip


def record(action, actor_id=None, target_type=None, target_id=None, **details):
    """Stage an AuditLog row: `actor_id` performed `action` on `target_type` #`target_id`.

    actor_id defaults to the signed-in user; the IP comes from the request.
    Returns the staged row (or None if it could not be built). Never raises:
    a malformed detail must not break the action it describes. The row is
    persisted only by the caller's commit.
    """
    try:
        from extensions import db
        from models import AuditLog

        ctx_actor, ip = _request_actor_and_ip()
        cleaned = _clean(details)
        entry = AuditLog(
            action=str(action)[:MAX_ACTION_LEN],
            actor_id=actor_id if actor_id is not None else ctx_actor,
            target_type=str(target_type)[:MAX_TARGET_TYPE_LEN] if target_type is not None else None,
            target_id=target_id,
            ip=ip,
            details=json.dumps(cleaned, sort_keys=True, default=str) if cleaned else None,
        )
        db.session.add(entry)
        logger.info("audit action=%s actor=%s target=%s:%s",
                    entry.action, entry.actor_id, target_type, target_id)
        return entry
    except Exception:  # pragma: no cover - defensive; see docstring
        logger.exception("Could not stage audit row for action=%s", action)
        return None
