"""Notifications (M2-S6): in-app only for now.

`notify()` stages a Notification row (no commit) and hands it to every
registered delivery channel. Only the in-app channel exists; an email or SMS
channel can be added later with `register_channel` without touching callers.
"""
import logging

from extensions import db
from models import Notification

logger = logging.getLogger(__name__)

KIND_LOW_ATTENDANCE = 'low_attendance'
TITLE_MAX = 200
LINK_MAX = 255

# Extra delivery channels: callables taking the staged Notification. They run
# before the caller's commit and must not commit or raise (errors are logged).
_channels = []


def register_channel(channel):
    """Add a delivery channel (e.g. a future email sender)."""
    _channels.append(channel)


def is_safe_link(link):
    """Only app-internal absolute paths are stored or followed."""
    return bool(link) and link.startswith('/') and not link.startswith('//') and '\\' not in link


def notify(user_id, kind, title, body=None, link=None):
    """Stage one notification for `user_id` (saved by the caller's commit)."""
    if link is not None and not is_safe_link(link):
        logger.warning("Dropping unsafe notification link for user %s", user_id)
        link = None
    note = Notification(user_id=user_id, kind=kind, title=str(title)[:TITLE_MAX], body=body,
                        link=link[:LINK_MAX] if link else None)
    db.session.add(note)
    for channel in _channels:
        try:
            channel(note)
        except Exception:  # a failing channel must not lose the in-app notification
            logger.exception("Notification channel %r failed", channel)
    return note


def unread_count(user_id):
    return Notification.query.filter(Notification.user_id == user_id, Notification.read_at.is_(None)).count()


# ---------------------------------------------------------------------------
# Event notifications. Each helper only stages rows (the caller's commit saves
# them together with the change), never raises (a failed notification must not
# undo the action) and never puts a password, key or face data in the text.
# ---------------------------------------------------------------------------

KIND_WELCOME = 'welcome'
KIND_ACCOUNT = 'account'
KIND_SECURITY = 'security'
KIND_COURSE = 'course'
KIND_CLASS = 'class'
KIND_ATTENDANCE = 'attendance'
KIND_FACE = 'face'

# Plain words for user fields, as shown to the person.
FIELD_WORDS = {'username': 'username', 'full_name': 'name', 'email': 'email address', 'role': 'role'}
STATUS_WORDS = {'present': 'present', 'late': 'late', 'absent': 'absent', 'excused': 'excused'}


def _safe(fn):
    """Decorator: log and swallow any error so the main action still succeeds."""
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception:
            logger.exception("Could not stage the %s notification", fn.__name__)
            return None
    wrapper.__name__ = fn.__name__
    wrapper.__doc__ = fn.__doc__
    return wrapper


def _url(endpoint, **values):
    """Internal link for a notification, or None outside a request."""
    from flask import url_for
    try:
        return url_for(endpoint, **values)
    except Exception:
        return None


def _home_endpoint(role):
    return {'admin': 'admin.dashboard', 'teacher': 'teacher.teacher_dashboard'}.get(role, 'student.student_dashboard')


def _join(words):
    words = list(words)
    if len(words) <= 1:
        return ''.join(words)
    return ', '.join(words[:-1]) + ' and ' + words[-1]


def save_now(stage, *args, **kwargs):
    """Stage a notification and commit it on its own (for actions that already
    committed, e.g. inside a service). Never raises."""
    from sqlalchemy.exc import SQLAlchemyError
    stage(*args, **kwargs)
    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("Could not save a %s notification", getattr(stage, '__name__', 'event'))


# --- account ---------------------------------------------------------------

@_safe
def welcome_on_login(user):
    """Every sign-in: a welcome note; the very first one says hello properly."""
    first = Notification.query.filter_by(user_id=user.id, kind=KIND_WELCOME).first() is None
    name = user.display_name
    if first:
        notify(user.id, KIND_WELCOME, f'Welcome to AttendEase, {name}!',
               'This is where you will see news about your account, courses and attendance.',
               _url(_home_endpoint(user.role)))
    else:
        notify(user.id, KIND_WELCOME, f'Welcome back, {name}!',
               "You just signed in. If this wasn't you, change your password now.",
               _url('account.password'))


@_safe
def welcome_new_account(user, by_admin):
    if by_admin:
        notify(user.id, KIND_ACCOUNT, 'Your account was created',
               f'An administrator created your {user.role} account. '
               'Please choose your own password from your account page.',
               _url('account.password'))
    else:
        notify(user.id, KIND_ACCOUNT, 'Your account was created',
               'Next, join your courses so your teachers can take your attendance.',
               _url('student.enroll_courses'))


@_safe
def account_changed_by_admin(user, fields, old_role=None):
    """Tell the person which of their details an administrator changed."""
    words = [FIELD_WORDS.get(f, f) for f in fields]
    if not words:
        return
    body = f'An administrator changed your {_join(words)}.'
    if 'email' in fields:
        body += f' Your email address is now {user.email}.'
    if 'username' in fields:
        body += f' Sign in with the username {user.username} from now on.'
    if old_role and old_role != user.role:
        body += f' Your role changed from {old_role} to {user.role}.'
    body += " If you think this is a mistake, contact your administrator."
    notify(user.id, KIND_ACCOUNT, 'Your account details were changed', body, _url('account.profile'))


@_safe
def account_status_changed(user):
    if user.is_active:
        notify(user.id, KIND_ACCOUNT, 'Your account is turned on again',
               'An administrator turned your account back on. You can sign in as usual.',
               _url(_home_endpoint(user.role)))
    else:
        notify(user.id, KIND_SECURITY, 'Your account was turned off',
               'An administrator turned off your account. Contact your administrator if you need access.')


@_safe
def password_reset_by_admin(user, must_change):
    body = 'An administrator reset your password and signed you out everywhere.'
    if must_change:
        body += ' You will be asked to choose a new password when you sign in.'
    notify(user.id, KIND_SECURITY, 'Your password was reset', body, _url('account.password'))


@_safe
def own_profile_changed(user, fields):
    words = [FIELD_WORDS.get(f, f) for f in fields]
    if not words:
        return
    notify(user.id, KIND_ACCOUNT, 'Your details were updated',
           f"You changed your {_join(words)}. If this wasn't you, change your password now.",
           _url('account.profile'))


@_safe
def own_password_changed(user):
    notify(user.id, KIND_SECURITY, 'Your password was changed',
           "You changed your password and were signed out on your other devices. "
           "If this wasn't you, contact your administrator now.",
           _url('account.password'))


# --- courses ---------------------------------------------------------------

def _course_label(course):
    return f'{course.name} ({course.code})'


@_safe
def course_assigned(teacher_id, course):
    notify(teacher_id, KIND_COURSE, f'You now teach {course.code}',
           f'An administrator gave you the course {_course_label(course)}.',
           _url('teacher.course_attendance', course_id=course.id))


@_safe
def course_unassigned(teacher_id, course):
    notify(teacher_id, KIND_COURSE, f'You no longer teach {course.code}',
           f'An administrator moved the course {_course_label(course)} to another teacher.',
           _url('teacher.course_management'))


@_safe
def course_new_teacher(student_ids, course, teacher):
    for sid in student_ids:
        notify(sid, KIND_COURSE, f'New teacher for {course.code}',
               f'{teacher.display_name} now teaches {_course_label(course)}.',
               _url('student.student_dashboard'))


@_safe
def course_updated(student_ids, course):
    for sid in student_ids:
        notify(sid, KIND_COURSE, f'{course.code} was updated',
               f'Your teacher changed the details of {_course_label(course)}.',
               _url('student.student_dashboard'))


@_safe
def course_deleted(student_ids, code, name):
    for sid in student_ids:
        notify(sid, KIND_COURSE, f'{code} was removed',
               f'Your teacher removed the course {name} ({code}). It no longer shows in your courses.',
               _url('student.student_dashboard'))


@_safe
def student_joined(student, course):
    notify(student.id, KIND_COURSE, f'You joined {course.code}',
           f'You are now in {_course_label(course)}. Your attendance will show here after each class.',
           _url('student.student_attendance'))
    notify(course.teacher_id, KIND_COURSE, f'New student in {course.code}',
           f'{student.display_name} joined {_course_label(course)}.',
           _url('teacher.course_students', course_id=course.id))


@_safe
def student_removed(student_id, course):
    notify(student_id, KIND_COURSE, f'You were removed from {course.code}',
           f'Your teacher removed you from {_course_label(course)}. '
           'Talk to your teacher if you think this is a mistake.',
           _url('student.enroll_courses'))


# --- classes and attendance -------------------------------------------------

@_safe
def class_started(student_ids, course, session_date):
    for sid in student_ids:
        notify(sid, KIND_CLASS, f'{course.code} class has started',
               f'Your teacher started the {course.name} class for {session_date:%d %b %Y}. '
               'Attendance is being taken now.',
               _url('student.student_attendance'))


@_safe
def class_deleted(student_ids, course, session_date):
    for sid in student_ids:
        notify(sid, KIND_CLASS, f'{course.code} class removed',
               f'Your teacher removed the {course.name} class of {session_date:%d %b %Y}. '
               'It no longer counts toward your attendance.',
               _url('student.student_attendance'))


@_safe
def attendance_marked(record, old_status, course, session_date, reason=None, source='manual',
                      is_correction=False):
    """Tell a student their mark for one class: a mark during class, or a later correction."""
    who = 'The camera' if source == 'system' else 'Your teacher'
    new = STATUS_WORDS.get(record.status, record.status)
    when = f'{session_date:%d %b %Y}'
    if is_correction and old_status and old_status != record.status:
        title = f'Your {course.code} attendance was changed'
        body = (f'Your attendance for {course.name} on {when} was changed from '
                f'{STATUS_WORDS.get(old_status, old_status)} to {new}.')
        if reason:
            body += f' Reason: {reason}'
    else:
        title = f'You were marked {new} in {course.code}'
        body = f'{who} marked you {new} for {course.name} on {when}.'
    notify(record.student_id, KIND_ATTENDANCE, title, body, _url('student.student_attendance'))


# --- face attendance --------------------------------------------------------

@_safe
def face_ready(user):
    notify(user.id, KIND_FACE, 'Face attendance is set up',
           'Your teacher can now mark you present with the camera. '
           'You can turn this off at any time, and your face data will be deleted.',
           _url('student.face_registration'))


@_safe
def face_removed(user):
    notify(user.id, KIND_FACE, 'Face attendance is turned off',
           'Your face data was deleted. Your teacher will mark your attendance by hand.',
           _url('student.face_registration'))


def notify_low_attendance(course, link):
    """At a session end: one notification per enrolled student of `course` below the threshold.

    Returns the number staged. A student gets at most one per call; the caller
    makes sure a session ends only once.
    """
    from services import attendance, settings  # local: services.attendance imports models

    threshold = settings.low_attendance_threshold()
    count = 0
    for (_, student_id), stats in attendance.stats_by_enrollment([course.id]).items():
        pct = stats.percentage
        if pct is None or pct >= threshold:
            continue
        notify(student_id, KIND_LOW_ATTENDANCE,
               f'Low attendance in {course.code}',
               f'Your attendance in {course.name} ({course.code}) is {pct}%. The minimum is {threshold}%.',
               link)
        count += 1
    return count
