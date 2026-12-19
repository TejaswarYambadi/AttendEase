"""Account settings for every signed-in user (M2-S5): /account and /account/password.

Both forms require the current password. A wrong current password counts as a
failed login attempt in the shared LoginThrottle (keyed on IP and username), so
a hijacked session cannot be used to guess the password without limit.
Passwords are never logged or written to the audit trail.
"""
import logging

from flask import Blueprint, current_app, flash, make_response, redirect, render_template, request, url_for
from flask_login import current_user, login_required, login_user
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from werkzeug.security import check_password_hash, generate_password_hash

from extensions import db
from models import User
from security import EMAIL_MAX_LENGTH, EMAIL_RE, clean_full_name, validate_password
from services import notifications as notification_service
from utils import audit

logger = logging.getLogger(__name__)

bp = Blueprint('account', __name__, url_prefix='/account')


def _no_store(response):
    """Account pages are personal: keep them out of shared caches."""
    response.headers['Cache-Control'] = 'no-store, max-age=0'
    response.headers['Pragma'] = 'no-cache'
    return response


def _check_current_password(password):
    """Verify the signed-in user's current password through the login throttle.

    Returns None when it is correct, else a user-facing error message.
    """
    throttle = current_app.extensions['login_throttle']
    ip, username = request.remote_addr, current_user.username
    if throttle.is_locked(ip, username):
        logger.warning("Account change refused (throttled) for user %s from %s", current_user.id, ip)
        return 'Too many wrong tries. Please wait a few minutes and try again.'
    if not password or not check_password_hash(current_user.password_hash, password):
        throttle.record_failure(ip, username)
        return 'Your current password is not right.'
    throttle.reset(ip, username)
    return None


def _render_profile(form, status=200):
    return _no_store(make_response(render_template('account/profile.html', form=form), status))


@bp.route('', methods=['GET', 'POST'])
@login_required
def profile():
    user = current_user._get_current_object()
    form = {'full_name': user.full_name or '', 'email': user.email}
    if request.method == 'POST':
        new_full_name, errors = clean_full_name(request.form.get('full_name'))
        form = {'full_name': new_full_name or '', 'email': (request.form.get('email') or '').strip()}
        if not form['email'] or len(form['email']) > EMAIL_MAX_LENGTH or not EMAIL_RE.fullmatch(form['email']):
            errors.append(f'Enter a valid email address (at most {EMAIL_MAX_LENGTH} characters).')
        if not errors:
            password_error = _check_current_password(request.form.get('current_password') or '')
            if password_error:
                errors.append(password_error)
        if not errors and form['email'] != user.email:
            if User.query.filter(User.email == form['email'], User.id != user.id).first():
                errors.append('Another account already uses this email.')
        if errors:
            for message in errors:
                flash(message, 'danger')
            return _render_profile(form, 400)

        changed = [field for field, value in (('full_name', new_full_name), ('email', form['email']))
                   if getattr(user, field) != value]
        if not changed:
            flash('No changes to save.', 'info')
            return redirect(url_for('account.profile'))

        user.full_name, user.email = new_full_name, form['email']
        # Field names only: values (including the old email) stay out of the audit row.
        audit.record('account.update', user.id, 'user', user.id, fields=changed)
        notification_service.own_profile_changed(user, changed)
        try:
            db.session.commit()
        except IntegrityError:
            # Lost a race with another account taking the same email.
            db.session.rollback()
            flash('Another account already uses this email.', 'danger')
            return _render_profile(form, 400)
        except SQLAlchemyError:
            db.session.rollback()
            logger.exception("Error updating account %s", user.id)
            flash('Could not save your profile. Please try again.', 'danger')
            return _render_profile(form, 500)

        flash('Your changes are saved.', 'success')
        return redirect(url_for('account.profile'))

    return _render_profile(form)


def _render_password(status=200):
    return _no_store(make_response(render_template('account/password.html'), status))


@bp.route('/password', methods=['GET', 'POST'])
@login_required
def password():
    user = current_user._get_current_object()  # the real User, for login_user below
    if request.method == 'POST':
        current = request.form.get('current_password') or ''
        new = request.form.get('new_password') or ''
        confirm = request.form.get('confirm_password') or ''

        password_error = _check_current_password(current)
        if password_error:
            flash(password_error, 'danger')
            return _render_password(400)
        errors = validate_password(new, confirm)
        if not errors and new == current:
            errors.append('Your new password must be different from your current one.')
        if errors:
            for message in errors:
                flash(message, 'danger')
            return _render_password(400)

        was_forced = bool(user.must_change_password)
        user.password_hash = generate_password_hash(new)
        # Ends every other session and remember-me cookie; this one is re-issued below.
        user.session_version = (user.session_version or 0) + 1
        user.must_change_password = False
        audit.record('account.password_change', user.id, 'user', user.id, forced=was_forced)
        notification_service.own_password_changed(user)
        try:
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            logger.exception("Error changing the password of user %s", user.id)
            flash('Could not change your password. Please try again.', 'danger')
            return _render_password(500)

        # Re-issue this session with the new version so the user stays signed in here.
        login_user(user, remember=True)
        flash('Password changed. You are now signed out on your other devices.', 'success')
        return redirect(url_for('account.profile'))

    return _render_password()
