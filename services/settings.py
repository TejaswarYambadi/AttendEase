"""Typed access to admin-configurable settings (M2-S6), stored in the `setting` table.

A missing row (or an unreadable value) means the default. Values are cached
per request in `flask.g`; `set_value` updates the cache too. Writes are staged
in the DB session and saved by the caller's commit (audit it in the same
transaction, see blueprints/admin.py settings).

Face settings (M3-S5) resolve in this order: environment variable (as loaded
into app.config by config.py) -> `setting` row -> config default. The face data
key is a secret: `face_data_key()` returns it for the crypto layer only; it is
never logged, audited or passed to a template (pages get `face_data_key_source()`).
Because the cache is per request, a saved value is used from the next request
(the next webcam frame) on, in every worker process.
"""
import logging
import math

from flask import current_app, g, has_app_context
from sqlalchemy.exc import SQLAlchemyError

from extensions import db

logger = logging.getLogger(__name__)

LATE_COUNTS_AS_PRESENT = 'late_counts_as_present'
LOW_ATTENDANCE_THRESHOLD = 'low_attendance_threshold'
# M3-S5: face tuning (None default = use the config default), institution name.
FACE_MATCH_THRESHOLD = 'face_match_threshold'
FACE_MATCH_MARGIN = 'face_match_margin'
FACE_SAMPLE_CONSISTENCY = 'face_sample_consistency'
SCHOOL_NAME = 'school_name'
# Raw (secret / internal) rows, not in DEFINITIONS: never cached in templates or logged.
FACE_DATA_KEY = 'face_data_key'
SETUP_CODE_HASH = 'setup_code_hash'

THRESHOLD_MIN = 1
THRESHOLD_MAX = 100
SCHOOL_NAME_MAX = 100

# key -> (type, default)
DEFINITIONS = {
    LATE_COUNTS_AS_PRESENT: (bool, True),
    LOW_ATTENDANCE_THRESHOLD: (int, 75),
    FACE_MATCH_THRESHOLD: (float, None),
    FACE_MATCH_MARGIN: (float, None),
    FACE_SAMPLE_CONSISTENCY: (float, None),
    SCHOOL_NAME: (str, ''),
}

# setting key -> (app.config name, allowed range check, built-in default)
FACE_TUNING = {
    FACE_MATCH_THRESHOLD: ('FACE_MATCH_THRESHOLD', lambda v: 0.0 < v < 1.0, 0.363),
    FACE_MATCH_MARGIN: ('FACE_MATCH_MARGIN', lambda v: 0.0 <= v < 1.0, 0.05),
    FACE_SAMPLE_CONSISTENCY: ('FACE_SAMPLE_CONSISTENCY', lambda v: 0.0 < v <= 1.0, 0.6),
}

_TRUE = {'1', 'true', 'yes', 'on'}
_FALSE = {'0', 'false', 'no', 'off'}


def _parse(key, raw):
    """Stored string -> typed value; raises ValueError when it is not valid."""
    kind, _ = DEFINITIONS[key]
    if kind is str:
        value = ' '.join(str(raw).split())
        if key == SCHOOL_NAME and len(value) > SCHOOL_NAME_MAX:
            raise ValueError('school name too long')
        return value
    text = str(raw).strip().lower()
    if kind is float:
        value = float(text)
        if not math.isfinite(value) or not FACE_TUNING[key][1](value):
            raise ValueError(f'{key} out of range: {value}')
        return value
    if kind is bool:
        if text in _TRUE:
            return True
        if text in _FALSE:
            return False
        raise ValueError(f'not a boolean: {raw!r}')
    value = int(text)
    if key == LOW_ATTENDANCE_THRESHOLD and not THRESHOLD_MIN <= value <= THRESHOLD_MAX:
        raise ValueError(f'threshold out of range: {value}')
    return value


def _serialize(key, value):
    kind, _ = DEFINITIONS[key]
    if kind is str:
        return ' '.join(str(value).split())
    if kind is float:
        return f'{float(value):.4f}'
    if kind is bool:
        return 'true' if value else 'false'
    return str(int(value))


def _cache():
    if not has_app_context():
        return {}
    if not hasattr(g, '_attendease_settings'):
        g._attendease_settings = {}
    return g._attendease_settings


def get(key):
    """The typed value of `key`, or its default when unset or invalid. Never raises for a known key."""
    if key not in DEFINITIONS:
        raise KeyError(key)
    cache = _cache()
    if key in cache:
        return cache[key]
    default = DEFINITIONS[key][1]
    value = default
    try:
        from models import Setting
        row = db.session.get(Setting, key)
        if row is not None:
            value = _parse(key, row.value)
    except ValueError:
        logger.warning("Invalid stored value for setting %s; using the default", key)
    except SQLAlchemyError:
        # e.g. the `setting` table is missing because 0006 has not been applied yet.
        logger.exception("Could not read setting %s; using the default", key)
    cache[key] = value
    return value


def set_value(key, value):
    """Validate and stage `key` = `value` (no commit). Raises ValueError when invalid."""
    if key not in DEFINITIONS:
        raise KeyError(key)
    from models import Setting
    stored = _serialize(key, value)
    typed = _parse(key, stored)  # same validation as reads
    row = db.session.get(Setting, key)
    if row is None:
        db.session.add(Setting(key=key, value=stored))
    else:
        row.value = stored
    _cache()[key] = typed
    return typed


def clear_cache():
    """Forget cached values (after a rollback of a settings change)."""
    if has_app_context():
        for name in ('_attendease_settings', '_attendease_raw_settings'):
            if hasattr(g, name):
                delattr(g, name)


def late_counts_as_present():
    return get(LATE_COUNTS_AS_PRESENT)


def low_attendance_threshold():
    return get(LOW_ATTENDANCE_THRESHOLD)


def school_name():
    return get(SCHOOL_NAME)


# ---------------------------------------------------------------- face settings (M3-S5)

def _from_env(config_name):
    return config_name in current_app.config.get('FACE_SETTINGS_FROM_ENV', ())


def face_setting(key):
    """Threshold / margin / consistency: environment -> saved setting -> config default."""
    config_name, _, builtin = FACE_TUNING[key]
    configured = float(current_app.config.get(config_name, builtin))
    if _from_env(config_name):
        return configured
    saved = get(key)
    return configured if saved is None else float(saved)


def face_setting_source(key):
    """'environment', 'database' or 'default' for a face tuning setting."""
    if _from_env(FACE_TUNING[key][0]):
        return 'environment'
    return 'default' if get(key) is None else 'database'


def face_match_threshold():
    return face_setting(FACE_MATCH_THRESHOLD)


def face_match_margin():
    return face_setting(FACE_MATCH_MARGIN)


def face_sample_consistency():
    return face_setting(FACE_SAMPLE_CONSISTENCY)


def _raw_cache():
    if not has_app_context():
        return {}
    if not hasattr(g, '_attendease_raw_settings'):
        g._attendease_raw_settings = {}
    return g._attendease_raw_settings


def get_raw(key):
    """The stored string for an internal key (face key, setup code hash), or None. Never logged."""
    cache = _raw_cache()
    if key in cache:
        return cache[key]
    value = None
    try:
        from models import Setting
        row = db.session.get(Setting, key)
        value = row.value if row is not None else None
    except SQLAlchemyError:
        db.session.rollback()
        logger.warning("Could not read internal setting %s (is the database migrated?)", key)
    cache[key] = value
    return value


def set_raw(key, value):
    """Stage an internal row (value None deletes it). No commit; the caller commits."""
    from models import Setting
    row = db.session.get(Setting, key)
    if value is None:
        if row is not None:
            db.session.delete(row)
    elif row is None:
        db.session.add(Setting(key=key, value=value))
    else:
        row.value = value
    _raw_cache()[key] = value


def face_data_key():
    """The face data key for encrypting/decrypting templates, or None.

    FACE_DATA_KEY from the environment (app.config) wins; otherwise the copy
    saved from Admin > System. The value is for face.crypto only: never log,
    audit, flash, render or return it.
    """
    configured = current_app.config.get('FACE_DATA_KEY')
    if configured:
        return configured
    return get_raw(FACE_DATA_KEY)


def face_data_key_source():
    """'environment', 'database' or None (missing). Safe to show; it never contains the key."""
    if current_app.config.get('FACE_DATA_KEY'):
        return 'environment'
    return 'database' if get_raw(FACE_DATA_KEY) else None


def face_data_key_in_database():
    """True when a key copy is saved in the `setting` table (whatever the environment says)."""
    return bool(get_raw(FACE_DATA_KEY))
