"""Login, student self-registration and logout."""
import logging

from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required, login_user, logout_user
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from werkzeug.security import check_password_hash, generate_password_hash

from extensions import db
from models import User
from security import is_safe_next, validate_registration
from services import notifications as notification_service
from utils import audit

logger = logging.getLogger(__name__)

bp = Blueprint('auth', __name__)

USERNAME_AUDIT_MAX = 64

# Role-only areas: a ?next= link into another role's area is ignored after login
# (e.g. an admin logs out on /admin/users and a teacher then logs in on the same page).
ROLE_AREAS = {'/admin': 'admin', '/teacher': 'teacher', '/student': 'student'}


def _next_fits_role(path, role):
    """True unless `path` points into an area reserved for a different role."""
    clean = (path or '').split('?', 1)[0].split('#', 1)[0]
    for prefix, area_role in ROLE_AREAS.items():
        if clean == prefix or clean.startswith(prefix + '/'):
            return role == area_role
    return True


def _audit_login_event(action, actor_id, target_id, **details):
    """Write a standalone login audit row (its own commit). Never raises:
    a failed audit write must not block or reveal anything about the login.
    The password is never passed here."""
    audit.record(action, actor_id, 'user', target_id, **details)
    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("Could not save the %s audit row", action)


@bp.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('main.index'))

    if request.method == 'POST':
        username = (request.form.get('username') or '').strip()
        password = request.form.get('password') or ''
        throttle = current_app.extensions['login_throttle']
        client_ip = request.remote_addr

        # Locked keys are refused before the password is even checked.
        if throttle.is_locked(client_ip, username):
            logger.warning("Login refused (throttled) from %s", client_ip)
            flash('Too many failed login attempts. Please try again later.', 'danger')
            return render_template('login.html'), 429

        user = User.query.filter_by(username=username).first() if username else None

        if user and check_password_hash(user.password_hash, password):
            throttle.reset(client_ip, username)
            # Only revealed after a correct password, so it leaks nothing to a guesser.
            if not user.is_active:
                logger.info("Login refused for disabled account %s", user.id)
                _audit_login_event('auth.login_failed', None, user.id,
                                   username=user.username, reason='account_disabled')
                flash('Account is disabled. Contact your administrator.', 'danger')
                return render_template('login.html'), 403
            login_user(user, remember=True)
            # The welcome notification is saved by the audit row's commit.
            notification_service.welcome_on_login(user)
            _audit_login_event('auth.login', user.id, user.id)
            # Only same-site relative paths are honoured; anything else is ignored.
            next_page = request.args.get('next')
            if not is_safe_next(next_page) or not _next_fits_role(next_page, user.role):
                next_page = None
            flash(f'Welcome back, {user.username}!', 'success')

            if user.role == 'admin':
                return redirect(next_page or url_for('admin.dashboard'))
            elif user.role == 'teacher':
                return redirect(next_page or url_for('teacher.teacher_dashboard'))
            else:
                return redirect(next_page or url_for('student.student_dashboard'))
        else:
            throttle.record_failure(client_ip, username)
            # Username (as typed, trimmed) and IP only; the password is never recorded.
            _audit_login_event('auth.login_failed', None, user.id if user else None,
                               username=username[:USERNAME_AUDIT_MAX],
                               reason='bad_password' if user else 'unknown_user')
            flash('That username or password is not right. Please try again.', 'danger')

    return render_template('login.html')

@bp.route('/register', methods=['GET', 'POST'])
def register():
    if current_user.is_authenticated:
        return redirect(url_for('main.index'))

    if request.method == 'POST':
        username = (request.form.get('username') or '').strip()
        email = (request.form.get('email') or '').strip()
        password = request.form.get('password') or ''
        confirm_password = request.form.get('confirm_password') or ''
        # Public registration is student-only; any posted `role` is ignored.
        # Teacher and admin accounts are created by an administrator
        # (the /admin/users page, or `flask create-user`).
        role = 'student'

        # Server-side validation (the browser checks are only a convenience).
        errors = validate_registration(username, email, password, confirm_password)
        if errors:
            for message in errors:
                flash(message, 'danger')
            return render_template('register.html')

        # Check if username or email already exists
        if User.query.filter_by(username=username).first():
            flash('That username is already taken.', 'danger')
            return render_template('register.html')

        if User.query.filter_by(email=email).first():
            flash('Another account already uses this email.', 'danger')
            return render_template('register.html')

        # Create new user
        new_user = User(
            username=username,
            email=email,
            password_hash=generate_password_hash(password),
            role=role
        )

        try:
            db.session.add(new_user)
            db.session.flush()  # assigns new_user.id for the audit row
            audit.record('user.create', None, 'user', new_user.id, role=role, source='self_registration')
            notification_service.welcome_new_account(new_user, by_admin=False)
            db.session.commit()
        except IntegrityError:
            # A concurrent registration took the same username or email.
            db.session.rollback()
            flash('That username or email is already taken.', 'danger')
            return render_template('register.html')
        except SQLAlchemyError:
            db.session.rollback()
            logger.exception("Error registering a new account")
            flash('Could not create the account. Please try again.', 'danger')
            return render_template('register.html'), 500

        flash('Account created successfully! You can now log in.', 'success')
        return redirect(url_for('auth.login'))

    return render_template('register.html')

@bp.route('/logout', methods=['POST'])
@login_required
def logout():
    # Recorded before logout_user() so the actor is still known.
    _audit_login_event('auth.logout', current_user.id, current_user.id)
    logout_user()
    flash('You have been logged out', 'info')
    return redirect(url_for('main.index'))
