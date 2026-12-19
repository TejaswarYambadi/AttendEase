"""Administrator area (/admin/*): dashboard, user management, all-courses view,
academic structure (years, terms, current term), classrooms, attendance policy
settings and the audit log.

Every view is admin-only (`admin_required`: other roles get a 403) and every
form posts a CSRF token (global CSRFProtect). Users are never deleted; they are
deactivated. Each mutation calls `utils.audit.record` before its commit, so
the AuditLog row is saved in the same transaction as the change (M2-S4).
"""
import csv
import logging
from datetime import date, datetime, time, timedelta, timezone
from io import StringIO

from flask import (Blueprint, Response, abort, flash, make_response, redirect, render_template, request,
                   stream_with_context, url_for)
from flask_login import current_user, login_required, login_user
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import joinedload
from werkzeug.security import generate_password_hash

from extensions import db
from models import AcademicYear, AttendanceSession, AuditLog, Classroom, Course, Enrollment, Term, User, as_utc
from security import (clean_full_name, generate_temp_password, validate_identity, validate_password,
                      validate_registration)
from services import attendance as attendance_service
from services import notifications as notification_service
from services import settings as attendance_settings
from utils import audit
from utils.decorators import admin_required
from utils.http import _csv_safe, _parse_int, _term_filter_arg
from utils.pagination import like_pattern, paginate, search_arg

logger = logging.getLogger(__name__)

bp = Blueprint('admin', __name__, url_prefix='/admin')

ROLES = ('admin', 'teacher', 'student')
STATUSES = ('active', 'inactive')
USERS_PER_PAGE = 25
LIST_PER_PAGE = 25  # courses and classrooms (M4-S4)
YEARS_PER_PAGE = 10
ATTENDANCE_WINDOW_DAYS = 30
AT_RISK_LIMIT = 20  # rows in the dashboard's low-attendance table (M2-S6)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _get_user_or_404(user_id):
    user = db.session.get(User, user_id)
    if user is None:
        abort(404)
    return user


def _active_admin_count():
    return User.query.filter_by(role='admin', is_active=True).count()


def _is_last_active_admin(user):
    """True when `user` is the only active admin left."""
    return user.role == 'admin' and user.is_active and _active_admin_count() <= 1


def _role_change_error(user, new_role):
    """Return a message explaining why `user` may not move to `new_role`, else None."""
    if new_role == user.role:
        return None
    if user.role == 'admin':
        if user.id == current_user.id:
            return 'You cannot remove your own administrator role.'
        if _is_last_active_admin(user):
            return 'This is the only active administrator. Make another user an administrator first.'
    if user.role == 'teacher' and Course.query.filter_by(teacher_id=user.id).count() > 0:
        return "Give this teacher's courses to another teacher first."
    return None


def _no_store(response):
    """Keep pages that show a password out of browser and proxy caches."""
    response.headers['Cache-Control'] = 'no-store, max-age=0'
    response.headers['Pragma'] = 'no-cache'
    return response


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------

@bp.route('/')
@login_required
@admin_required
def admin_home():
    return redirect(url_for('admin.dashboard'))


@bp.route('/dashboard')
@login_required
@admin_required
def dashboard():
    # View-model (M4-S2): users, term, sessions, audit, face status; bounded queries.
    # Local import keeps this story's change inside the view (admin.py is shared with M3-S5).
    from services import dashboards
    return render_template('admin/dashboard.html', **dashboards.admin_view(ROLES, ATTENDANCE_WINDOW_DAYS))


# ---------------------------------------------------------------------------
# Attendance policy settings (M2-S6)
# ---------------------------------------------------------------------------

def _settings_form():
    return {
        'late_counts_as_present': attendance_settings.late_counts_as_present(),
        'low_attendance_threshold': attendance_settings.low_attendance_threshold(),
    }


@bp.route('/settings', methods=['GET', 'POST'])
@login_required
@admin_required
def settings():
    form = _settings_form()
    if request.method == 'POST':
        late_counts = request.form.get('late_counts_as_present') == 'on'
        raw_threshold = (request.form.get('low_attendance_threshold') or '').strip()
        threshold = _parse_int(raw_threshold) if raw_threshold.isdigit() else None
        if threshold is None or not (attendance_settings.THRESHOLD_MIN <= threshold
                                     <= attendance_settings.THRESHOLD_MAX):
            flash(f'Minimum attendance must be a whole number from '
                  f'{attendance_settings.THRESHOLD_MIN} to {attendance_settings.THRESHOLD_MAX}.', 'danger')
            form = {'late_counts_as_present': late_counts, 'low_attendance_threshold': raw_threshold}
            return render_template('admin/settings.html', form=form), 400

        new_values = {attendance_settings.LATE_COUNTS_AS_PRESENT: late_counts,
                      attendance_settings.LOW_ATTENDANCE_THRESHOLD: threshold}
        changes = {key: {'before': form[key], 'after': value}
                   for key, value in new_values.items() if form[key] != value}
        if not changes:
            flash('No changes to save.', 'info')
            return redirect(url_for('admin.settings'))

        try:
            for key in changes:
                attendance_settings.set_value(key, new_values[key])
            # Audited in the same transaction as the change.
            audit.record('settings.update', current_user.id, 'setting', None, changes=changes)
            db.session.commit()
        except (ValueError, SQLAlchemyError):
            db.session.rollback()
            attendance_settings.clear_cache()
            logger.exception("Error saving attendance settings")
            flash('Could not save the settings. Please try again.', 'danger')
            return render_template('admin/settings.html', form=_settings_form()), 500

        flash('Attendance settings saved.', 'success')
        return redirect(url_for('admin.settings'))

    return render_template('admin/settings.html', form=form)


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------

@bp.route('/users')
@login_required
@admin_required
def users():
    q = search_arg()
    role = request.args.get('role') or ''
    status = request.args.get('status') or ''

    query = User.query
    if q:
        # Partial, case-insensitive match on username, email or full name; wildcards are literal.
        pattern = like_pattern(q)
        query = query.filter(or_(User.username.ilike(pattern, escape='\\'),
                                 User.email.ilike(pattern, escape='\\'),
                                 User.full_name.ilike(pattern, escape='\\')))
    if role in ROLES:
        query = query.filter(User.role == role)
    else:
        role = ''
    if status in STATUSES:
        query = query.filter(User.is_active.is_(status == 'active'))
    else:
        status = ''

    pagination = paginate(query.order_by(User.username, User.id), USERS_PER_PAGE)
    return render_template('admin/users.html', pagination=pagination, users=pagination.items,
                           q=q, role=role, status=status, roles=ROLES, statuses=STATUSES)


@bp.route('/users/new', methods=['GET', 'POST'])
@login_required
@admin_required
def user_new():
    form = {'username': '', 'full_name': '', 'email': '', 'role': 'student'}
    if request.method == 'POST':
        full_name, name_errors = clean_full_name(request.form.get('full_name'))
        form = {
            'username': (request.form.get('username') or '').strip(),
            'full_name': full_name or '',
            'email': (request.form.get('email') or '').strip(),
            'role': request.form.get('role') or '',
        }
        password = request.form.get('password') or ''
        confirm = request.form.get('confirm_password') or ''

        errors = validate_registration(form['username'], form['email'], password, confirm) + name_errors
        if form['role'] not in ROLES:
            errors.append('Choose a valid role.')
        if not errors:
            if User.query.filter_by(username=form['username']).first():
                errors.append('That username is already taken.')
            if User.query.filter_by(email=form['email']).first():
                errors.append('Another account already uses this email.')
        if errors:
            for message in errors:
                flash(message, 'danger')
            return render_template('admin/user_form.html', form=form, user=None, roles=ROLES), 400

        user = User(username=form['username'], email=form['email'], role=form['role'],
                    full_name=full_name, password_hash=generate_password_hash(password), is_active=True, session_version=0)
        try:
            db.session.add(user)
            db.session.flush()  # assigns user.id for the audit row
            audit.record('user.create', current_user.id, 'user', user.id, role=user.role)
            notification_service.welcome_new_account(user, by_admin=True)
            db.session.commit()
        except IntegrityError:
            # Lost a race with another create using the same username/email.
            db.session.rollback()
            flash('That username or email is already in use.', 'danger')
            return render_template('admin/user_form.html', form=form, user=None, roles=ROLES), 400
        except SQLAlchemyError:
            db.session.rollback()
            logger.exception("Error creating user")
            flash('Could not create the user. Please try again.', 'danger')
            return render_template('admin/user_form.html', form=form, user=None, roles=ROLES), 500

        flash(f"User '{user.username}' created.", 'success')
        return redirect(url_for('admin.users'))

    return render_template('admin/user_form.html', form=form, user=None, roles=ROLES)


@bp.route('/users/<int:user_id>/edit', methods=['GET', 'POST'])
@login_required
@admin_required
def user_edit(user_id):
    user = _get_user_or_404(user_id)
    form = {'username': user.username, 'full_name': user.full_name or '', 'email': user.email, 'role': user.role}
    if request.method == 'POST':
        full_name, name_errors = clean_full_name(request.form.get('full_name'))
        form = {
            'username': (request.form.get('username') or '').strip(),
            'full_name': full_name or '',
            'email': (request.form.get('email') or '').strip(),
            'role': request.form.get('role') or '',
        }
        errors = validate_identity(form['username'], form['email']) + name_errors
        if form['role'] not in ROLES:
            errors.append('Choose a valid role.')
        else:
            role_error = _role_change_error(user, form['role'])
            if role_error:
                errors.append(role_error)
        if not errors:
            if User.query.filter(User.username == form['username'], User.id != user.id).first():
                errors.append('That username is already taken.')
            if User.query.filter(User.email == form['email'], User.id != user.id).first():
                errors.append('Another account already uses this email.')
        if errors:
            for message in errors:
                flash(message, 'danger')
            return render_template('admin/user_form.html', form=form, user=user, roles=ROLES), 400

        old_role = user.role
        changed = [field for field in ('username', 'email', 'role') if getattr(user, field) != form[field]]
        if user.full_name != full_name:
            changed.append('full_name')
        user.username, user.email, user.role = form['username'], form['email'], form['role']
        user.full_name = full_name
        # Audit rows share the commit below: both persist or neither does.
        if changed:
            audit.record('user.update', current_user.id, 'user', user.id, fields=changed)
        if old_role != user.role:
            audit.record('user.role_change', current_user.id, 'user', user.id,
                         before=old_role, after=user.role)
        # Tell the person what changed, unless the admin edited their own account.
        if changed and user.id != current_user.id:
            notification_service.account_changed_by_admin(user, changed, old_role=old_role)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash('That username or email is already in use.', 'danger')
            return render_template('admin/user_form.html', form=form, user=user, roles=ROLES), 400
        except SQLAlchemyError:
            db.session.rollback()
            logger.exception("Error updating user %s", user_id)
            flash('Could not update the user. Please try again.', 'danger')
            return render_template('admin/user_form.html', form=form, user=user, roles=ROLES), 500

        flash(f"User '{user.username}' updated.", 'success')
        return redirect(url_for('admin.users'))

    return render_template('admin/user_form.html', form=form, user=user, roles=ROLES)


@bp.route('/users/<int:user_id>/toggle-active', methods=['POST'])
@login_required
@admin_required
def user_toggle_active(user_id):
    user = _get_user_or_404(user_id)
    if user.is_active:
        if user.id == current_user.id:
            flash('You cannot deactivate your own account.', 'danger')
            return redirect(url_for('admin.users'))
        if _is_last_active_admin(user):
            flash('This is the last active administrator and cannot be deactivated.', 'danger')
            return redirect(url_for('admin.users'))
    user.is_active = not user.is_active
    action = 'user.activate' if user.is_active else 'user.deactivate'
    audit.record(action, current_user.id, 'user', user.id)
    notification_service.account_status_changed(user)
    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("Error changing active state of user %s", user_id)
        flash('Could not update the account. Please try again.', 'danger')
        return redirect(url_for('admin.users'))

    flash(f"User '{user.username}' {'activated' if user.is_active else 'deactivated'}.", 'success')
    return redirect(url_for('admin.users'))


@bp.route('/users/<int:user_id>/reset-password', methods=['POST'])
@login_required
@admin_required
def user_reset_password(user_id):
    user = _get_user_or_404(user_id)
    mode = request.form.get('mode')
    if mode == 'generate':
        new_password = generate_temp_password()
    elif mode == 'set':
        new_password = request.form.get('password') or ''
        errors = validate_password(new_password, request.form.get('confirm_password') or '')
        if errors:
            for message in errors:
                flash(message, 'danger')
            return redirect(url_for('admin.user_edit', user_id=user.id))
    else:
        flash('Choose how to reset the password.', 'danger')
        return redirect(url_for('admin.user_edit', user_id=user.id))

    user.password_hash = generate_password_hash(new_password)
    # Ends every existing session and remember-me cookie of this user.
    user.session_version = (user.session_version or 0) + 1
    # M2-S5: the user must pick their own password at next sign-in. Not for an
    # admin resetting their own password, who already chose (or saw) it here.
    user.must_change_password = user.id != current_user.id
    # Only the mode is recorded; the password never reaches logs or audit details.
    audit.record('user.password_reset', current_user.id, 'user', user.id, mode=mode,
                 must_change=user.must_change_password)
    if user.id != current_user.id:
        # Never includes the password itself.
        notification_service.password_reset_by_admin(user, user.must_change_password)
    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("Error resetting password of user %s", user_id)
        flash('Could not reset the password. Please try again.', 'danger')
        return redirect(url_for('admin.user_edit', user_id=user.id))

    if user.id == current_user.id:
        # Re-issue the admin's own session with the new version so they stay signed in.
        login_user(user, remember=True)

    response = make_response(render_template(
        'admin/reset_result.html', user=user,
        temp_password=new_password if mode == 'generate' else None,
    ))
    return _no_store(response)


# ---------------------------------------------------------------------------
# Courses
# ---------------------------------------------------------------------------

@bp.route('/courses')
@login_required
@admin_required
def courses():
    term_filter = _term_filter_arg()
    enrollment_counts = (db.session.query(Enrollment.course_id, func.count(Enrollment.id).label('n'))
                         .group_by(Enrollment.course_id).subquery())
    session_counts = (db.session.query(AttendanceSession.course_id, func.count(AttendanceSession.id).label('n'))
                      .group_by(AttendanceSession.course_id).subquery())
    query = (db.session.query(Course, User,
                              func.coalesce(enrollment_counts.c.n, 0),
                              func.coalesce(session_counts.c.n, 0))
             .join(User, Course.teacher_id == User.id)
             .outerjoin(enrollment_counts, enrollment_counts.c.course_id == Course.id)
             .outerjoin(session_counts, session_counts.c.course_id == Course.id)
             .options(joinedload(Course.term).joinedload(Term.academic_year), joinedload(Course.classroom)))
    q = search_arg()
    if q:
        pattern = like_pattern(q)
        query = query.filter(or_(Course.code.ilike(pattern, escape='\\'), Course.name.ilike(pattern, escape='\\'),
                                 User.username.ilike(pattern, escape='\\')))
    pagination = paginate(Course.filter_by_term(query, term_filter).order_by(Course.code, Course.id), LIST_PER_PAGE)
    teachers = User.query.filter_by(role='teacher', is_active=True).order_by(User.username).all()
    return render_template('admin/courses.html', rows=pagination.items, pagination=pagination, q=q,
                           teachers=teachers, terms=Term.all_ordered(), term_filter=term_filter)


@bp.route('/courses/<int:course_id>/reassign', methods=['POST'])
@login_required
@admin_required
def course_reassign(course_id):
    course = db.session.get(Course, course_id)
    if course is None:
        abort(404)
    teacher_id = request.form.get('teacher_id', type=int)
    teacher = db.session.get(User, teacher_id) if teacher_id else None
    if teacher is None or teacher.role != 'teacher' or not teacher.is_active:
        flash('Choose an active teacher.', 'danger')
        return redirect(url_for('admin.courses'))
    if teacher.id == course.teacher_id:
        flash(f"{course.code} is already taught by {teacher.username}.", 'info')
        return redirect(url_for('admin.courses'))

    old_teacher_id = course.teacher_id
    course.teacher_id = teacher.id
    audit.record('course.reassign', current_user.id, 'course', course.id,
                 before=old_teacher_id, after=teacher.id)
    notification_service.course_assigned(teacher.id, course)
    if old_teacher_id:
        notification_service.course_unassigned(old_teacher_id, course)
    notification_service.course_new_teacher(
        [e.student_id for e in Enrollment.query.filter_by(course_id=course.id).all()], course, teacher)
    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("Error reassigning course %s", course_id)
        flash('Could not reassign the course. Please try again.', 'danger')
        return redirect(url_for('admin.courses'))

    flash(f"{course.code} is now taught by {teacher.username}.", 'success')
    return redirect(url_for('admin.courses'))


# ---------------------------------------------------------------------------
# Academic structure: years and terms (M2-S3)
#
# Rules: start <= end; a term's dates fall inside its year's; at most one term
# is current (switching clears the old one in the same transaction); anything
# still referenced cannot be deleted, only archived.
# ---------------------------------------------------------------------------

NAME_MAX = 50
BUILDING_MAX = 100
CAPACITY_MAX = 10000


def _get_or_404(model, obj_id):
    obj = db.session.get(model, obj_id)
    if obj is None:
        abort(404)
    return obj


def _parse_date(raw):
    """ISO date (YYYY-MM-DD) from a form field, or None."""
    try:
        return date.fromisoformat((raw or '').strip())
    except ValueError:
        return None


def _plural(n, word):
    return f"{n} {word}{'' if n == 1 else 's'}"


def _commit(what, obj_id=None, audit_event=None):
    """Commit; on failure roll back, log, flash, and return False.

    `audit_event` (a no-argument callable that calls `audit.record`) runs after
    a flush, so new rows have their ids, and before the commit, so the audit
    row is saved by the same transaction as the change.

    IntegrityError means a unique name collided (lost a race with the
    pre-check); anything else is unexpected.
    """
    try:
        if audit_event is not None:
            db.session.flush()
            audit_event()
        db.session.commit()
        return True
    except IntegrityError:
        db.session.rollback()
        flash('That name is already in use.', 'danger')
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("Error saving %s %s", what, obj_id)
        flash(f'Could not save the {what}. Please try again.', 'danger')
    return False


def _read_period_form():
    """Name and dates from a year/term form, plus field errors."""
    form = {
        'name': (request.form.get('name') or '').strip(),
        'start_date': (request.form.get('start_date') or '').strip(),
        'end_date': (request.form.get('end_date') or '').strip(),
    }
    errors = []
    if not form['name']:
        errors.append('Name is required.')
    elif len(form['name']) > NAME_MAX:
        errors.append(f'Name must be at most {NAME_MAX} characters.')
    start, end = _parse_date(form['start_date']), _parse_date(form['end_date'])
    if start is None:
        errors.append('Enter a valid start date.')
    if end is None:
        errors.append('Enter a valid end date.')
    if start and end and start > end:
        errors.append('Start date must be on or before the end date.')
    return form, start, end, errors


@bp.route('/academic')
@login_required
@admin_required
def academic():
    q = search_arg()
    years_query = AcademicYear.query
    if q:
        # A year matches by its own name or the name of any of its terms.
        pattern = like_pattern(q)
        term_years = db.session.query(Term.academic_year_id).filter(Term.name.ilike(pattern, escape='\\'))
        years_query = years_query.filter(or_(AcademicYear.name.ilike(pattern, escape='\\'),
                                             AcademicYear.id.in_(term_years)))
    # joinedload on a collection would break LIMIT; terms load per year on the page (<= YEARS_PER_PAGE).
    pagination = paginate(years_query.order_by(AcademicYear.start_date.desc(), AcademicYear.id.desc()),
                          YEARS_PER_PAGE)
    years = pagination.items
    course_counts = dict(db.session.query(Course.term_id, func.count(Course.id))
                         .filter(Course.term_id.isnot(None)).group_by(Course.term_id).all())
    unassigned = Course.query.filter(Course.term_id.is_(None)).count()
    return render_template('admin/academic.html', years=years, course_counts=course_counts,
                           unassigned=unassigned, current_term=Term.current(), pagination=pagination, q=q)


@bp.route('/academic/years/new', methods=['GET', 'POST'])
@login_required
@admin_required
def year_new():
    form = {'name': '', 'start_date': '', 'end_date': ''}
    if request.method == 'POST':
        form, start, end, errors = _read_period_form()
        if not errors and AcademicYear.query.filter_by(name=form['name']).first():
            errors.append('An academic year with this name already exists.')
        if errors:
            for message in errors:
                flash(message, 'danger')
            return render_template('admin/year_form.html', form=form, year=None), 400

        year = AcademicYear(name=form['name'], start_date=start, end_date=end)
        db.session.add(year)
        if not _commit('academic year', audit_event=lambda: audit.record(
                'academic_year.create', current_user.id, 'academic_year', year.id)):
            return render_template('admin/year_form.html', form=form, year=None), 400
        flash(f"Academic year '{year.name}' created.", 'success')
        return redirect(url_for('admin.academic'))
    return render_template('admin/year_form.html', form=form, year=None)


@bp.route('/academic/years/<int:year_id>/edit', methods=['GET', 'POST'])
@login_required
@admin_required
def year_edit(year_id):
    year = _get_or_404(AcademicYear, year_id)
    form = {'name': year.name, 'start_date': year.start_date.isoformat(), 'end_date': year.end_date.isoformat()}
    if request.method == 'POST':
        form, start, end, errors = _read_period_form()
        if not errors:
            if AcademicYear.query.filter(AcademicYear.name == form['name'], AcademicYear.id != year.id).first():
                errors.append('An academic year with this name already exists.')
            # Shrinking the year must not leave any of its terms outside it.
            for term in year.terms:
                if term.start_date < start or term.end_date > end:
                    errors.append(f"Term '{term.name}' ({term.start_date} to {term.end_date}) "
                                  "would fall outside these dates.")
        if errors:
            for message in errors:
                flash(message, 'danger')
            return render_template('admin/year_form.html', form=form, year=year), 400

        year.name, year.start_date, year.end_date = form['name'], start, end
        if not _commit('academic year', year.id, audit_event=lambda: audit.record(
                'academic_year.update', current_user.id, 'academic_year', year.id)):
            return render_template('admin/year_form.html', form=form, year=year), 400
        flash(f"Academic year '{year.name}' updated.", 'success')
        return redirect(url_for('admin.academic'))
    return render_template('admin/year_form.html', form=form, year=year)


@bp.route('/academic/years/<int:year_id>/toggle-archive', methods=['POST'])
@login_required
@admin_required
def year_toggle_archive(year_id):
    year = _get_or_404(AcademicYear, year_id)
    if not year.is_archived and any(t.is_current for t in year.terms):
        flash('This year has the current term. Set a term in another year as current first.', 'danger')
        return redirect(url_for('admin.academic'))
    year.is_archived = not year.is_archived
    action = 'academic_year.archive' if year.is_archived else 'academic_year.unarchive'
    if _commit('academic year', year.id,
               audit_event=lambda: audit.record(action, current_user.id, 'academic_year', year.id)):
        flash(f"Academic year '{year.name}' {'archived' if year.is_archived else 'restored'}.", 'success')
    return redirect(url_for('admin.academic'))


@bp.route('/academic/years/<int:year_id>/delete', methods=['POST'])
@login_required
@admin_required
def year_delete(year_id):
    year = _get_or_404(AcademicYear, year_id)
    n_terms = Term.query.filter_by(academic_year_id=year.id).count()
    if n_terms:
        flash(f"This year has {_plural(n_terms, 'term')}, so it can't be deleted. Archive it instead.", 'danger')
        return redirect(url_for('admin.academic'))
    name = year.name
    db.session.delete(year)
    if _commit('academic year', year_id, audit_event=lambda: audit.record(
            'academic_year.delete', current_user.id, 'academic_year', year_id, name=name)):
        flash(f"Academic year '{name}' deleted.", 'success')
    return redirect(url_for('admin.academic'))


def _term_errors(year, form, start, end, term=None):
    """Year-dependent term checks: inside the year's dates, name unique within the year."""
    errors = []
    if start and end and (start < year.start_date or end > year.end_date):
        errors.append(f"Term dates must fall inside {year.name} ({year.start_date} to {year.end_date}).")
    clash = Term.query.filter(Term.academic_year_id == year.id, Term.name == form['name'])
    if term is not None:
        clash = clash.filter(Term.id != term.id)
    if form['name'] and clash.first():
        errors.append(f"{year.name} already has a term named '{form['name']}'.")
    return errors


@bp.route('/academic/years/<int:year_id>/terms/new', methods=['GET', 'POST'])
@login_required
@admin_required
def term_new(year_id):
    year = _get_or_404(AcademicYear, year_id)
    form = {'name': '', 'start_date': '', 'end_date': ''}
    if request.method == 'POST':
        form, start, end, errors = _read_period_form()
        errors += _term_errors(year, form, start, end)
        if errors:
            for message in errors:
                flash(message, 'danger')
            return render_template('admin/term_form.html', form=form, year=year, term=None), 400

        term = Term(academic_year_id=year.id, name=form['name'], start_date=start, end_date=end)
        db.session.add(term)
        if not _commit('term', audit_event=lambda: audit.record(
                'term.create', current_user.id, 'term', term.id, academic_year_id=year.id)):
            return render_template('admin/term_form.html', form=form, year=year, term=None), 400
        flash(f"Term '{term.label}' created.", 'success')
        return redirect(url_for('admin.academic'))
    return render_template('admin/term_form.html', form=form, year=year, term=None)


@bp.route('/academic/terms/<int:term_id>/edit', methods=['GET', 'POST'])
@login_required
@admin_required
def term_edit(term_id):
    term = _get_or_404(Term, term_id)
    year = term.academic_year
    form = {'name': term.name, 'start_date': term.start_date.isoformat(), 'end_date': term.end_date.isoformat()}
    if request.method == 'POST':
        form, start, end, errors = _read_period_form()
        errors += _term_errors(year, form, start, end, term=term)
        if errors:
            for message in errors:
                flash(message, 'danger')
            return render_template('admin/term_form.html', form=form, year=year, term=term), 400

        term.name, term.start_date, term.end_date = form['name'], start, end
        if not _commit('term', term.id, audit_event=lambda: audit.record(
                'term.update', current_user.id, 'term', term.id)):
            return render_template('admin/term_form.html', form=form, year=year, term=term), 400
        flash(f"Term '{term.label}' updated.", 'success')
        return redirect(url_for('admin.academic'))
    return render_template('admin/term_form.html', form=form, year=year, term=term)


@bp.route('/academic/terms/<int:term_id>/make-current', methods=['POST'])
@login_required
@admin_required
def term_make_current(term_id):
    term = _get_or_404(Term, term_id)
    if not term.is_available:
        flash("An archived term, or a term in an archived year, can't be the current term.", 'danger')
        return redirect(url_for('admin.academic'))
    if term.is_current:
        flash(f"'{term.label}' is already the current term.", 'info')
        return redirect(url_for('admin.academic'))

    previous = Term.current()
    # Clear the old current term and set the new one in a single transaction.
    Term.query.filter(Term.id != term.id, Term.is_current.is_(True)).update(
        {Term.is_current: False}, synchronize_session='fetch')
    term.is_current = True
    previous_id = previous.id if previous else None
    if _commit('term', term.id, audit_event=lambda: audit.record(
            'term.make_current', current_user.id, 'term', term.id, before=previous_id, after=term.id)):
        flash(f"'{term.label}' is now the current term.", 'success')
    return redirect(url_for('admin.academic'))


@bp.route('/academic/terms/<int:term_id>/toggle-archive', methods=['POST'])
@login_required
@admin_required
def term_toggle_archive(term_id):
    term = _get_or_404(Term, term_id)
    if not term.is_archived and term.is_current:
        flash('This is the current term. Set another term as current before archiving it.', 'danger')
        return redirect(url_for('admin.academic'))
    term.is_archived = not term.is_archived
    action = 'term.archive' if term.is_archived else 'term.unarchive'
    if _commit('term', term.id, audit_event=lambda: audit.record(action, current_user.id, 'term', term.id)):
        flash(f"Term '{term.label}' {'archived' if term.is_archived else 'restored'}.", 'success')
    return redirect(url_for('admin.academic'))


@bp.route('/academic/terms/<int:term_id>/delete', methods=['POST'])
@login_required
@admin_required
def term_delete(term_id):
    term = _get_or_404(Term, term_id)
    n_courses = Course.query.filter_by(term_id=term.id).count()
    if n_courses:
        flash(f"This term has {_plural(n_courses, 'course')}, so it can't be deleted. Archive it instead.", 'danger')
        return redirect(url_for('admin.academic'))
    label, was_current = term.label, term.is_current
    db.session.delete(term)
    if _commit('term', term_id, audit_event=lambda: audit.record(
            'term.delete', current_user.id, 'term', term_id, name=label)):
        flash(f"Term '{label}' deleted.", 'success')
        if was_current:
            flash('There is no current term now, so students see courses from all open terms.', 'warning')
    return redirect(url_for('admin.academic'))


# ---------------------------------------------------------------------------
# Classrooms (M2-S3)
# ---------------------------------------------------------------------------

def _read_classroom_form(room=None):
    form = {
        'name': (request.form.get('name') or '').strip(),
        'building': (request.form.get('building') or '').strip(),
        'capacity': (request.form.get('capacity') or '').strip(),
    }
    errors = []
    if not form['name']:
        errors.append('Name is required.')
    elif len(form['name']) > NAME_MAX:
        errors.append(f'Name must be at most {NAME_MAX} characters.')
    else:
        clash = Classroom.query.filter(Classroom.name == form['name'])
        if room is not None:
            clash = clash.filter(Classroom.id != room.id)
        if clash.first():
            errors.append('A classroom with this name already exists.')
    if len(form['building']) > BUILDING_MAX:
        errors.append(f'Building must be at most {BUILDING_MAX} characters.')
    capacity = None
    if form['capacity']:
        # Optional, but when given it must be a whole number in range.
        capacity = _parse_int(form['capacity']) if form['capacity'].isdigit() else None
        if capacity is None or capacity > CAPACITY_MAX:
            errors.append(f'Capacity must be a whole number from 1 to {CAPACITY_MAX}.')
    return form, capacity, errors


@bp.route('/classrooms')
@login_required
@admin_required
def classrooms():
    q = search_arg()
    query = Classroom.query
    if q:
        pattern = like_pattern(q)
        query = query.filter(or_(Classroom.name.ilike(pattern, escape='\\'),
                                 Classroom.building.ilike(pattern, escape='\\')))
    pagination = paginate(query.order_by(Classroom.is_archived, Classroom.name, Classroom.id), LIST_PER_PAGE)
    rooms = pagination.items
    course_counts = {}
    if rooms:
        course_counts = dict(db.session.query(Course.classroom_id, func.count(Course.id))
                             .filter(Course.classroom_id.in_([r.id for r in rooms]))
                             .group_by(Course.classroom_id).all())
    return render_template('admin/classrooms.html', rooms=rooms, course_counts=course_counts,
                           pagination=pagination, q=q)


@bp.route('/classrooms/new', methods=['GET', 'POST'])
@login_required
@admin_required
def classroom_new():
    form = {'name': '', 'building': '', 'capacity': ''}
    if request.method == 'POST':
        form, capacity, errors = _read_classroom_form()
        if errors:
            for message in errors:
                flash(message, 'danger')
            return render_template('admin/classroom_form.html', form=form, room=None), 400
        room = Classroom(name=form['name'], building=form['building'] or None, capacity=capacity)
        db.session.add(room)
        if not _commit('classroom', audit_event=lambda: audit.record(
                'classroom.create', current_user.id, 'classroom', room.id)):
            return render_template('admin/classroom_form.html', form=form, room=None), 400
        flash(f"Classroom '{room.name}' created.", 'success')
        return redirect(url_for('admin.classrooms'))
    return render_template('admin/classroom_form.html', form=form, room=None)


@bp.route('/classrooms/<int:room_id>/edit', methods=['GET', 'POST'])
@login_required
@admin_required
def classroom_edit(room_id):
    room = _get_or_404(Classroom, room_id)
    form = {'name': room.name, 'building': room.building or '',
            'capacity': '' if room.capacity is None else str(room.capacity)}
    if request.method == 'POST':
        form, capacity, errors = _read_classroom_form(room)
        if errors:
            for message in errors:
                flash(message, 'danger')
            return render_template('admin/classroom_form.html', form=form, room=room), 400
        room.name, room.building, room.capacity = form['name'], form['building'] or None, capacity
        if not _commit('classroom', room.id, audit_event=lambda: audit.record(
                'classroom.update', current_user.id, 'classroom', room.id)):
            return render_template('admin/classroom_form.html', form=form, room=room), 400
        flash(f"Classroom '{room.name}' updated.", 'success')
        return redirect(url_for('admin.classrooms'))
    return render_template('admin/classroom_form.html', form=form, room=room)


@bp.route('/classrooms/<int:room_id>/toggle-archive', methods=['POST'])
@login_required
@admin_required
def classroom_toggle_archive(room_id):
    room = _get_or_404(Classroom, room_id)
    room.is_archived = not room.is_archived
    action = 'classroom.archive' if room.is_archived else 'classroom.unarchive'
    if _commit('classroom', room.id,
               audit_event=lambda: audit.record(action, current_user.id, 'classroom', room.id)):
        flash(f"Classroom '{room.name}' {'archived' if room.is_archived else 'restored'}.", 'success')
    return redirect(url_for('admin.classrooms'))


@bp.route('/classrooms/<int:room_id>/delete', methods=['POST'])
@login_required
@admin_required
def classroom_delete(room_id):
    room = _get_or_404(Classroom, room_id)
    n_courses = Course.query.filter_by(classroom_id=room.id).count()
    if n_courses:
        flash(f"This classroom has {_plural(n_courses, 'course')}, so it can't be deleted. Archive it instead.", 'danger')
        return redirect(url_for('admin.classrooms'))
    name = room.name
    db.session.delete(room)
    if _commit('classroom', room_id, audit_event=lambda: audit.record(
            'classroom.delete', current_user.id, 'classroom', room_id, name=name)):
        flash(f"Classroom '{name}' deleted.", 'success')
    return redirect(url_for('admin.classrooms'))


# ---------------------------------------------------------------------------
# Audit log (M2-S4): read-only list and CSV export. Rows are append-only; no
# route edits or deletes them.
# ---------------------------------------------------------------------------

AUDIT_PER_PAGE = 50
AUDIT_FILTER_MAX = 64


def _audit_filters(notify=True):
    """Read the audit list filters from the query string.

    Returns (filters dict for the template/links, SQLAlchemy query). Dates are
    calendar days in UTC, inclusive; an invalid date is ignored with a notice.
    """
    args = request.args
    filters = {
        'actor': (args.get('actor') or '').strip()[:AUDIT_FILTER_MAX],
        'action': (args.get('action') or '').strip()[:AUDIT_FILTER_MAX],
        'target_type': (args.get('target_type') or '').strip()[:AUDIT_FILTER_MAX],
        'date_from': (args.get('date_from') or '').strip(),
        'date_to': (args.get('date_to') or '').strip(),
    }
    query = (db.session.query(AuditLog, User.username)
             .outerjoin(User, AuditLog.actor_id == User.id))

    if filters['actor']:
        actor = User.query.filter(func.lower(User.username) == filters['actor'].lower()).first()
        # An unknown username matches nothing rather than everything.
        query = query.filter(AuditLog.actor_id == (actor.id if actor else -1))
    if filters['action']:
        # Prefix match ("attendance." finds mark and correct); LIKE wildcards are literal.
        escaped = filters['action'].replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
        query = query.filter(AuditLog.action.like(f'{escaped}%', escape='\\'))
    if filters['target_type']:
        query = query.filter(AuditLog.target_type == filters['target_type'])

    for key, label in (('date_from', 'From'), ('date_to', 'To')):
        if not filters[key]:
            continue
        day = _parse_date(filters[key])
        if day is None:
            if notify:
                flash(f"The '{label}' date isn't a real date, so it was ignored.", 'warning')
            filters[key] = ''
            continue
        start = datetime.combine(day, time.min, tzinfo=timezone.utc)
        if key == 'date_from':
            query = query.filter(AuditLog.created_at >= start)
        else:
            query = query.filter(AuditLog.created_at < start + timedelta(days=1))

    return filters, query.order_by(AuditLog.created_at.desc(), AuditLog.id.desc())


@bp.route('/audit')
@login_required
@admin_required
def audit_log():
    filters, query = _audit_filters()
    pagination = paginate(query, AUDIT_PER_PAGE)
    rows = [{'entry': entry, 'actor': username, 'created_at': as_utc(entry.created_at),
             'details': entry.details_dict()} for entry, username in pagination.items]
    target_types = [t for (t,) in db.session.query(AuditLog.target_type)
                    .filter(AuditLog.target_type.isnot(None)).distinct().order_by(AuditLog.target_type)]
    link_args = {k: v for k, v in filters.items() if v}
    return render_template('admin/audit.html', rows=rows, pagination=pagination, filters=filters,
                           link_args=link_args, target_types=target_types)


@bp.route('/audit/export')
@login_required
@admin_required
def audit_export():
    """CSV of every row matching the current filters, streamed in batches.

    Cells are formula-safe (`_csv_safe`); times are UTC ISO 8601.
    """
    _, query = _audit_filters(notify=False)

    def generate():
        buffer = StringIO()
        writer = csv.writer(buffer)

        def flush():
            data = buffer.getvalue()
            buffer.seek(0)
            buffer.truncate(0)
            return data

        writer.writerow(['Time (UTC)', 'Actor ID', 'Actor', 'Action', 'Target type', 'Target ID', 'IP', 'Details'])
        yield '\ufeff' + flush()  # BOM so Excel reads UTF-8
        try:
            for i, (entry, username) in enumerate(query.yield_per(500), start=1):
                created = as_utc(entry.created_at)
                writer.writerow([
                    created.isoformat() if created else '',
                    entry.actor_id if entry.actor_id is not None else '',
                    _csv_safe(username),
                    _csv_safe(entry.action),
                    _csv_safe(entry.target_type),
                    entry.target_id if entry.target_id is not None else '',
                    _csv_safe(entry.ip),
                    _csv_safe(entry.details),
                ])
                if i % 500 == 0:
                    yield flush()
        except SQLAlchemyError:
            # Headers are already sent; end the file with a marker instead of a silent truncation.
            logger.exception("Error streaming the audit export")
            writer.writerow(['ERROR: export incomplete, please retry'])
        yield flush()

    filename = f"audit_log_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.csv"
    response = Response(stream_with_context(generate()), mimetype='text/csv; charset=utf-8')
    response.headers['Content-Disposition'] = f'attachment; filename="{filename}"'
    response.headers['Cache-Control'] = 'no-store, max-age=0'
    return response
