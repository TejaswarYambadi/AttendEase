"""Request-parsing and response helpers shared by the blueprints."""
from flask import jsonify, request


def _json_body():
    """Return the request's JSON object, or None if the body is missing,
    malformed, not JSON, or not a JSON object."""
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else None


def _csv_safe(value):
    """Neutralise spreadsheet formula injection: prefix cells that start with = + - @ (or tab/CR) with a quote."""
    text = '' if value is None else str(value)
    if text and text[0] in ('=', '+', '-', '@', '\t', '\r'):
        return "'" + text
    return text


def _parse_int(value):
    """Parse a positive integer id from JSON or form input; None if invalid."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _term_filter_arg(name='term'):
    """Parse a `?term=` list filter: '' (all terms), 'none' (unassigned) or a term id (int)."""
    raw = (request.args.get(name) or '').strip()
    if raw == 'none':
        return 'none'
    return _parse_int(raw) or ''


def _wants_json():
    """True when the caller is a JSON client (the fetch endpoints)."""
    return request.is_json or request.accept_mimetypes.best == 'application/json'


def _invalid_body():
    return jsonify({'success': False, 'message': 'Invalid request body'}), 400
