"""Local development server entry point.

    python main.py

Binds ATTENDEASE_HOST (default 127.0.0.1) and PORT (default 5000). Debug is off
unless ATTENDEASE_ENV=development and FLASK_DEBUG=1. For real deployments use a
WSGI server pointed at wsgi:app instead of this dev server.
"""
import os
import sys

from dotenv import load_dotenv

DEFAULT_HOST = '127.0.0.1'
DEFAULT_PORT = 5000


def get_run_options(app):
    """Return (host, port, debug) for app.run, derived from the environment and app config."""
    host = os.environ.get('ATTENDEASE_HOST') or DEFAULT_HOST
    port_value = os.environ.get('PORT') or str(DEFAULT_PORT)
    try:
        port = int(port_value)
    except ValueError:
        raise ValueError(f"PORT must be an integer, got {port_value!r}") from None
    if not 0 < port < 65536:
        raise ValueError(f"PORT must be between 1 and 65535, got {port}")
    return host, port, bool(app.config.get('DEBUG', False))


def main():
    load_dotenv()
    from app import create_app

    try:
        app = create_app()
        host, port, debug = get_run_options(app)
    except (RuntimeError, ValueError) as exc:
        print(f"AttendEase failed to start: {exc}", file=sys.stderr)
        return 1
    # debug is passed explicitly so FLASK_DEBUG cannot switch it on outside development.
    app.run(host=host, port=port, debug=debug)
    return 0


if __name__ == "__main__":
    sys.exit(main())
