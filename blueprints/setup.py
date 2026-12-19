"""First-run setup wizard (/setup, M3-S5): no command line needed for a fresh install.

While no active administrator exists:
  * a one-time setup code is generated at start-up, logged once to the server console
    ("Setup code: ...") and stored only as a hash in the `setting` table;
  * every page (except static files and /setup itself) redirects to /setup.

Steps: 1. setup code (rate-limited with the login throttle) -> 2. institution name ->
3. optional face recognition (generate the data key + download the models in the
background) -> 4. create the administrator. Creating the administrator completes setup
(audited `setup.complete`), deletes the code and sends the admin to the login page.
Once an active admin exists every /setup URL answers 404.

The steps after the code are bound to the code: the session holds a digest of the stored
code hash, so a restart (which issues a new code) sends the visitor back to step 1.
"""
import hashlib
import logging
import os
import secrets

from flask import (Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request,
                   session, url_for)
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from werkzeug.security import check_password_hash, generate_password_hash

from extensions import db
from models import User
from security import validate_registration
from services import settings
from services import system as system_service
from utils import audit
from utils.http import _wants_json

logger = logging.getLogger(__name__)

bp = Blueprint('setup', __name__, url_prefix='/setup')

# No look-alike characters (0/O, 1/I/L) so the code is easy to copy from a console.
CODE_ALPHABET = 'ABCDEFGHJKMNPQRSTUVWXYZ23456789'
CODE_LENGTH = 12
THROTTLE_KEY = '__setup_code__'   # LoginThrottle "username" for setup-code attempts
SESSION_CODE = 'setup_code_ok'
SESSION_JOB = 'setup_models_job'
JOB_OWNER = 'setup'
STEPS = ('Setup code', 'School', 'Camera attendance', 'Your account')
# Development only: a fixed, easy-to-paste code (user request for local testing).
# Override with ATTENDEASE_SETUP_CODE. Never used outside ATTENDEASE_ENV=development.
DEV_SETUP_CODE = 'ATTENDEASE26'


# ---------------------------------------------------------------- helpers

def _admin_exists():
    return db.session.query(User.id).filter_by(role='admin', is_active=True).first() is not None


def _normalize(code):
    return ''.join(ch for ch in (code or '').upper() if ch.isalnum())


def _digest(stored_hash):
    return hashlib.sha256(stored_hash.encode('utf-8')).hexdigest()


def issue_setup_code():
    """Generate, store (hashed) and log a new setup code. Returns True if one was issued."""
    raw = None
    if current_app.config.get('ATTENDEASE_ENV') == 'development':
        # Fixed code for local testing; must normalise to CODE_LENGTH alphanumerics.
        fixed = _normalize(os.environ.get('ATTENDEASE_SETUP_CODE') or DEV_SETUP_CODE)
        if len(fixed) == CODE_LENGTH:
            raw = fixed
        else:
            logger.warning("ATTENDEASE_SETUP_CODE must have %d letters/digits; using a random code", CODE_LENGTH)
    if raw is None:
        raw = ''.join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
    try:
        settings.set_raw(settings.SETUP_CODE_HASH, generate_password_hash(raw))
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        logger.warning("Could not store a setup code (is the database migrated?)")
        return False
    shown = '-'.join(raw[i:i + 4] for i in range(0, CODE_LENGTH, 4))
    # Logged once on purpose: the operator copies it from the console into /setup.
    # (WARNING when LOG_LEVEL hides INFO, so the code is always visible.)
    level = logging.INFO if logger.isEnabledFor(logging.INFO) else logging.WARNING
    logger.log(level, "Setup code: %s  (open /setup in the browser to create the first administrator)", shown)
    return True


def init_app(app):
    """Issue a setup code at start-up while no active admin exists, and install the redirect gate.

    No code is issued while a CLI command (other than `flask run`) loads the app: that would
    invalidate the code of a running server's wizard. /setup issues one lazily if needed.
    """
    app.before_request(_setup_gate)
    if system_service.cli_command_running():
        return
    with app.app_context():
        try:
            if _admin_exists():
                app.extensions['setup_complete'] = True
                if settings.get_raw(settings.SETUP_CODE_HASH):
                    settings.set_raw(settings.SETUP_CODE_HASH, None)   # stale code from an earlier run
                    db.session.commit()
            else:
                issue_setup_code()
        except SQLAlchemyError:
            db.session.rollback()
            logger.warning("Setup check skipped at start-up: the database is not ready yet")


def _setup_gate():
    """Send every request to /setup until an active admin exists (then cache that per process)."""
    if current_app.extensions.get('setup_complete'):
        return None
    endpoint = request.endpoint or ''
    if endpoint == 'static' or endpoint.startswith('setup.'):
        return None
    try:
        exists = _admin_exists()
    except SQLAlchemyError:
        db.session.rollback()
        return None   # database not ready: let the page report its own error
    if exists:
        current_app.extensions['setup_complete'] = True
        return None
    if _wants_json():
        return jsonify({'success': False, 'message': 'AttendEase is not set up yet. Open /setup.'}), 503
    return redirect(url_for('setup.start'))


def _require_pending():
    """404 once setup is complete (an active admin exists)."""
    if _admin_exists():
        current_app.extensions['setup_complete'] = True
        abort(404)


def _code_verified():
    stored = settings.get_raw(settings.SETUP_CODE_HASH)
    return bool(stored) and session.get(SESSION_CODE) == _digest(stored)


def _guard_step():
    """For steps 2-4: 404 when set up, else back to step 1 unless the code was entered."""
    _require_pending()
    if not _code_verified():
        flash('Enter the setup code first.', 'warning')
        return redirect(url_for('setup.start'))
    return None


def _face_state():
    from face.models import resolve_models_dir, verify_models
    models = verify_models(resolve_models_dir(current_app))
    return {
        'key_source': settings.face_data_key_source(),
        'models_ok': all(state == 'ok' for state in models.values()),
        'job': system_service.get_job(session.get(SESSION_JOB), owner=JOB_OWNER),
    }


def _render(template, step, status=200, **context):
    return render_template(template, step=step, steps=STEPS, **context), status


# ---------------------------------------------------------------- step 1: setup code

@bp.route('', methods=['GET', 'POST'])
def start():
    _require_pending()
    if settings.get_raw(settings.SETUP_CODE_HASH) is None:
        issue_setup_code()   # e.g. the tables did not exist yet at start-up
    if request.method == 'GET':
        if _code_verified():
            return redirect(url_for('setup.school'))
        return _render('setup/code.html', 1)

    throttle = current_app.extensions['login_throttle']
    ip = request.remote_addr
    if throttle.is_locked(ip, THROTTLE_KEY):
        logger.warning("Setup code refused (throttled) from %s", ip)
        flash('Too many wrong setup codes. Please try again later.', 'danger')
        return _render('setup/code.html', 1, 429)

    stored = settings.get_raw(settings.SETUP_CODE_HASH)
    code = _normalize(request.form.get('setup_code'))
    if stored and len(code) == CODE_LENGTH and check_password_hash(stored, code):
        throttle.reset(ip, THROTTLE_KEY)
        session[SESSION_CODE] = _digest(stored)
        audit.record('setup.code_accepted', None, 'setup', None)
        _commit_quietly()
        return redirect(url_for('setup.school'))

    locked = throttle.record_failure(ip, THROTTLE_KEY)
    audit.record('setup.code_failed', None, 'setup', None, locked=locked)
    _commit_quietly()
    if locked:
        flash('Too many wrong setup codes. Please try again later.', 'danger')
        return _render('setup/code.html', 1, 429)
    flash('That setup code is not correct. Please check it and try again.', 'danger')
    return _render('setup/code.html', 1, 400)


def _commit_quietly():
    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("Could not save a setup audit row")


# ---------------------------------------------------------------- step 2: institution

@bp.route('/school', methods=['GET', 'POST'])
def school():
    redirect_to = _guard_step()
    if redirect_to:
        return redirect_to
    name = settings.school_name()
    if request.method == 'POST':
        name = ' '.join((request.form.get('school_name') or '').split())
        if not name or len(name) > settings.SCHOOL_NAME_MAX:
            return _render('setup/school.html', 2, 400, school_name=name,
                           error=f'Enter the institution name (1-{settings.SCHOOL_NAME_MAX} characters).')
        before = settings.school_name()
        try:
            settings.set_value(settings.SCHOOL_NAME, name)
            if before != name:
                audit.record('settings.update', None, 'setting', None,
                             changes={settings.SCHOOL_NAME: {'before': before, 'after': name}}, via='setup')
            db.session.commit()
        except (ValueError, SQLAlchemyError):
            db.session.rollback()
            settings.clear_cache()
            logger.exception("Could not save the institution name during setup")
            return _render('setup/school.html', 2, 500, school_name=name,
                           error='Could not save. Please try again.')
        return redirect(url_for('setup.face'))
    return _render('setup/school.html', 2, school_name=name, error=None)


# ---------------------------------------------------------------- step 3: face recognition (optional)

@bp.route('/face', methods=['GET', 'POST'])
def face():
    redirect_to = _guard_step()
    if redirect_to:
        return redirect_to
    if request.method == 'POST':
        if request.form.get('action') == 'skip':
            return redirect(url_for('setup.admin'))
        # One click: generate the data key (unless one is configured) and download the models.
        if settings.face_data_key_source() is None:
            try:
                system_service.generate_face_key(via='setup')
            except system_service.SystemActionError as exc:
                flash(str(exc), 'danger')
                return redirect(url_for('setup.face'))
        from face.models import resolve_models_dir
        job = system_service.start_job('models', JOB_OWNER, system_service.model_download_job,
                                       resolve_models_dir(current_app), single=True)
        if job.owner == JOB_OWNER:
            session[SESSION_JOB] = job.id
        return redirect(url_for('setup.face'))
    return _render('setup/face.html', 3, state=_face_state())


@bp.route('/jobs/<job_id>')
def job_status(job_id):
    _require_pending()
    if not _code_verified():
        abort(404)
    job = system_service.get_job(job_id, owner=JOB_OWNER)
    if job is None:
        abort(404)
    response = jsonify(job.public())
    response.headers['Cache-Control'] = 'no-store'
    return response


# ---------------------------------------------------------------- step 4: administrator

@bp.route('/admin', methods=['GET', 'POST'])
def admin():
    redirect_to = _guard_step()
    if redirect_to:
        return redirect_to
    form = {'username': '', 'email': ''}
    if request.method == 'POST':
        form = {'username': (request.form.get('username') or '').strip(),
                'email': (request.form.get('email') or '').strip()}
        password = request.form.get('password') or ''
        errors = validate_registration(form['username'], form['email'], password,
                                       request.form.get('confirm_password') or '')
        if not errors:
            if User.query.filter_by(username=form['username']).first():
                errors.append('That username is already taken.')
            if User.query.filter_by(email=form['email']).first():
                errors.append('That email address is already used by another account.')
        if errors:
            return _render('setup/admin.html', 4, 400, form=form, errors=errors)

        user = User(username=form['username'], email=form['email'], role='admin',
                    password_hash=generate_password_hash(password))
        try:
            _require_pending()   # re-check right before writing
            db.session.add(user)
            db.session.flush()
            audit.record('user.create', None, 'user', user.id, role='admin', source='setup')
            audit.record('setup.complete', None, 'user', user.id,
                         face_key_configured=settings.face_data_key_source() is not None,
                         school_name_set=bool(settings.school_name()))
            settings.set_raw(settings.SETUP_CODE_HASH, None)
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            return _render('setup/admin.html', 4, 400, form=form,
                           errors=['That username or email address is already used.'])
        except SQLAlchemyError:
            db.session.rollback()
            logger.exception("Could not create the first administrator")
            return _render('setup/admin.html', 4, 500, form=form,
                           errors=['Could not create the account. Please try again.'])
        current_app.extensions['setup_complete'] = True
        session.pop(SESSION_CODE, None)
        session.pop(SESSION_JOB, None)
        logger.info("Setup complete: first administrator created (user %s)", user.id)
        flash('Setup complete. Sign in with your new administrator account.', 'success')
        return redirect(url_for('auth.login'))
    return _render('setup/admin.html', 4, form=form, errors=[])
