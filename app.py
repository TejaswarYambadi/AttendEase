"""AttendEase application factory.

Importing this module has no side effects: no app is built, no database is
touched and no user is created. Call `create_app()` (or use `wsgi.py` /
`main.py`) to get an application.

On start-up (M3-S5) an empty or out-of-date SQLite database is migrated to head
(after a backup; AUTO_MIGRATE, see services.system), and while no active
administrator exists a one-time setup code is logged and every page leads to the
/setup wizard. The CLI commands in cli.py remain optional alternatives.
"""
import logging
import os
import secrets

from flask import Flask, jsonify, redirect, render_template, request, url_for
from flask_login import current_user
from flask_wtf.csrf import CSRFError

from config import get_config
from extensions import csrf, db, login_manager, migrate
from security import init_login_throttle

logger = logging.getLogger(__name__)

# Alembic scripts live next to this file, whatever the current directory is.
MIGRATIONS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'migrations')


def _handle_csrf_error(error):
    """Missing/invalid CSRF token: 400 with no state change.

    JSON callers (the fetch endpoints) get a JSON body; browsers get a friendly
    page. The token itself is never logged.
    """
    logger.warning("CSRF check failed for %s %s: %s", request.method, request.path, error.description)
    if request.is_json or request.accept_mimetypes.best == 'application/json':
        return jsonify({'success': False, 'message': 'CSRF token missing or invalid'}), 400
    return render_template('400.html', reason=error.description), 400


def _configure_logging(level_name):
    """Basic logging setup; a no-op if the host (gunicorn, pytest...) already configured it."""
    level = getattr(logging, level_name, logging.INFO)
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(
            level=level,
            format='%(asctime)s %(levelname)s [%(name)s] %(message)s',
        )
    else:
        root.setLevel(level)


def _apply_secret_key(app, config):
    """Enforce the secret-key rules. Never logs or echoes the key itself."""
    if config.SECRET_KEY:
        app.config['SECRET_KEY'] = config.SECRET_KEY
        return
    if config.REQUIRE_SECRET_KEY:
        raise RuntimeError(
            f"FLASK_SECRET_KEY is not set. It is required when ATTENDEASE_ENV={config.ENV_NAME}. "
            "Generate one with: python -c \"import secrets; print(secrets.token_hex(32))\""
        )
    # Development/testing only: an ephemeral key. Sessions do not survive a restart.
    app.config['SECRET_KEY'] = secrets.token_hex(32)
    logger.warning(
        "FLASK_SECRET_KEY is not set; using a random key for this %s process. "
        "Sessions will be invalidated on restart.", config.ENV_NAME
    )


# Endpoints a user flagged must_change_password may still reach (M2-S5).
PASSWORD_CHANGE_ALLOWED_ENDPOINTS = frozenset({'account.password', 'auth.logout', 'static'})


def _enforce_password_change():
    """After an admin reset, send the user to /account/password until they change it.

    JSON (fetch) callers get a 403 JSON body instead of a redirect they cannot follow.
    """
    if request.endpoint in PASSWORD_CHANGE_ALLOWED_ENDPOINTS:
        return None
    if not (current_user.is_authenticated and getattr(current_user, 'must_change_password', False)):
        return None
    if request.is_json or request.accept_mimetypes.best == 'application/json':
        return jsonify({'success': False, 'message': 'You must change your password first.'}), 403
    return redirect(url_for('account.password'))


def create_app(config_name=None):
    """Build and configure the Flask application.

    config_name: 'development', 'testing' or 'production'. Defaults to the
    ATTENDEASE_ENV environment variable, else 'production'.
    Raises RuntimeError if a required setting (FLASK_SECRET_KEY) is missing and
    ValueError for an unknown config name.
    """
    config = get_config(config_name)
    _configure_logging(config.LOG_LEVEL)

    app = Flask(__name__)
    app.config.from_object(config)
    # Flask seeds DEBUG from FLASK_DEBUG on its own; force the config's value so
    # debug can only be enabled in development.
    app.config['DEBUG'] = config.DEBUG
    app.config['ATTENDEASE_ENV'] = config.ENV_NAME
    _apply_secret_key(app, config)

    db.init_app(app)
    migrate.init_app(app, db, directory=MIGRATIONS_DIR)
    login_manager.init_app(app)
    csrf.init_app(app)
    app.register_error_handler(CSRFError, _handle_csrf_error)
    init_login_throttle(app)

    # Imported here so the models register on `db` and routes can import them.
    from models import User

    @login_manager.user_loader
    def load_user(user_id):
        """Resolve '<id>:<session_version>' (User.get_id) to an active user.

        A session from before session versions existed (a bare id), a stale
        version (password was reset) or a deactivated account yields None,
        which Flask-Login treats as signed out.
        """
        try:
            raw_id, raw_version = str(user_id).split(':', 1)
            uid, version = int(raw_id), int(raw_version)
        except (TypeError, ValueError):
            return None
        user = db.session.get(User, uid)
        if user is None or not user.is_active or (user.session_version or 0) != version:
            return None
        return user

    app.before_request(_enforce_password_change)

    # Bring an empty/outdated SQLite database to head before anything reads it (M3-S5).
    from services import system as system_service
    system_service.auto_migrate(app)

    from routes import register_routes
    register_routes(app)

    # First-run setup (M3-S5): setup code while no admin exists, /setup redirect gate.
    from blueprints import setup as setup_blueprint
    setup_blueprint.init_app(app)

    # Attendance % template helpers (`pct` filter, `pct_class`) - M2-S6.
    from services import attendance as attendance_service
    attendance_service.init_app(app)

    @app.template_filter('local_time')
    def local_time(value, style='datetime'):
        """<time> for a stored UTC datetime; ui.js shows it in the viewer's time zone.

        style: 'datetime' (19 Dec 2026, 14:05), 'short' (19 Dec 14:05) or 'date'.
        Without JS the UTC text stays, labelled so nobody misreads it.
        """
        from markupsafe import Markup, escape
        from models import as_utc
        if value is None:
            return ''
        utc = as_utc(value)
        fallback = utc.strftime({'date': '%d %b %Y', 'short': '%d %b %H:%M'}.get(style, '%d %b %Y, %H:%M'))
        if style != 'date':
            fallback += ' UTC'
        return Markup('<time class="local-time" datetime="{}" data-style="{}">{}</time>').format(
            escape(utc.isoformat()), escape(style), escape(fallback))

    # Face engine v2 (M3-S1): logs whether FACE_DATA_KEY is configured; never blocks start-up.
    import face
    face.init_app(app)

    from cli import register_cli
    register_cli(app)

    logger.info("AttendEase app created (env=%s, debug=%s)", config.ENV_NAME, app.config['DEBUG'])
    return app
