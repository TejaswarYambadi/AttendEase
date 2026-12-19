"""View-models for the three role dashboards (M4-S2).

Each builder returns the template context for one dashboard. Rules:
- Every query is scoped to the viewer: a student sees only their own records,
  a teacher only their own courses. The admin sees institution totals.
- Queries are grouped aggregates or bounded lists (LIMIT): the query count does
  not grow with the number of courses, students or sessions.
- Panels that depend on another story render only when its route exists
  (`has_endpoint`), so the dashboards work in whatever order stories landed.
- The face panel never claims accuracy; it shows "Not evaluated" unless an
  evaluation result is stored.
"""
import logging
from datetime import date, timedelta

from flask import current_app
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import joinedload

from extensions import db
from models import (AttendanceChange, AttendanceRecord, AttendanceSession, AuditLog, BiometricConsent, Course,
                    Enrollment, FaceTemplate, RecognitionEvent, Setting, Term, User, as_utc)
from services import attendance
from services import face_enrollment
from services import settings

logger = logging.getLogger(__name__)

AT_RISK_LIMIT = 10          # rows in the at-risk panels
RECENT_RECORDS_LIMIT = 10   # student "recent attendance" rows
CORRECTIONS_LIMIT = 5       # teacher "recent corrections" rows
PENDING_REVIEW_LIMIT = 10   # teacher sessions with unconfirmed face matches
AUDIT_LIMIT = 10            # admin "recent activity" rows
EXTRA_SESSION_ROWS = 10     # teacher sessions listed beyond today's (at most one per course)
# Setting keys an evaluation result may be stored under (M3-S5 web face-eval); guarded lookup.
FACE_EVAL_SETTING_PREFIX = 'face_eval'


def has_endpoint(name):
    """True when the route `name` is registered (feature-presence guard for templates)."""
    return name in current_app.view_functions


def _course_options():
    # Term.label reads the academic year; load both up front (no per-course lazy loads).
    return (joinedload(Course.term).joinedload(Term.academic_year), joinedload(Course.classroom))


def _on_or_after_enrollment():
    """The session counts for the student (same rule as services.attendance)."""
    return or_(Enrollment.enrolled_at.is_(None), AttendanceSession.date >= func.date(Enrollment.enrolled_at))


# ---------------------------------------------------------------- student

def student_view(user, today=None):
    """Context for templates/student/dashboard.html (only `user`'s own data)."""
    today = today or date.today()
    threshold = settings.low_attendance_threshold()

    rows = (db.session.query(Course, Enrollment.enrolled_at)
            .join(Enrollment, Enrollment.course_id == Course.id)  # inner join skips orphan enrollments
            .filter(Enrollment.student_id == user.id)
            .options(*_course_options())
            .order_by(Course.code).all())
    stats = attendance.student_stats(user.id)
    empty = attendance.Stats(late_counts=settings.late_counts_as_present())

    courses = []
    for course, enrolled_at in rows:
        s = stats.get(course.id, empty)
        courses.append({'course': course, 'enrolled_at': enrolled_at, 'stats': s, 'percentage': s.percentage})
    by_id = {item['course'].id: item['course'] for item in courses}

    attended = sum(item['stats'].attended for item in courses)
    eligible = sum(item['stats'].eligible for item in courses)
    at_risk_courses = [item for item in courses
                       if item['percentage'] is not None and item['percentage'] < threshold]

    today_sessions, recent = [], []
    if by_id:
        # Today's sessions of the student's courses, with their own mark if any (one query).
        for session, status in (db.session.query(AttendanceSession, AttendanceRecord.status)
                                .outerjoin(AttendanceRecord, and_(AttendanceRecord.session_id == AttendanceSession.id,
                                                                  AttendanceRecord.student_id == user.id))
                                .filter(AttendanceSession.course_id.in_(list(by_id)),
                                        AttendanceSession.date == today)
                                .order_by(AttendanceSession.start_time).all()):
            today_sessions.append({'session': session, 'course': by_id.get(session.course_id),
                                   'status': status, 'active': session.end_time is None})

        # The last sessions that count for the student, newest first (one bounded query).
        for session, status in (db.session.query(AttendanceSession, AttendanceRecord.status)
                                .join(Enrollment, and_(Enrollment.course_id == AttendanceSession.course_id,
                                                       Enrollment.student_id == user.id,
                                                       _on_or_after_enrollment()))
                                .outerjoin(AttendanceRecord, and_(AttendanceRecord.session_id == AttendanceSession.id,
                                                                  AttendanceRecord.student_id == user.id))
                                .filter(AttendanceSession.date <= today)
                                .order_by(AttendanceSession.date.desc(), AttendanceSession.id.desc())
                                .limit(RECENT_RECORDS_LIMIT).all()):
            recent.append({'session': session, 'course': by_id.get(session.course_id), 'status': status})

    return {
        'courses': courses,
        'threshold': threshold,
        'overall_pct': attendance.percentage(attended, eligible),
        'attended': attended,
        'eligible': eligible,
        'at_risk_courses': at_risk_courses,
        'today_sessions': today_sessions,
        'recent': recent,
        'face': _student_face(user),
        'today': today,
    }


def _student_face(user):
    """Enrollment / consent state for the face card; never raises."""
    try:
        status = face_enrollment.enrollment_status(user)
    except SQLAlchemyError:
        logger.exception("Could not read face enrollment status for user %s", user.id)
        return None
    return {'state': status.state, 'samples': status.samples, 'enrolled_at': status.enrolled_at,
            'has_consent': status.has_consent}


# ---------------------------------------------------------------- teacher

def teacher_view(user, today=None):
    """Context for templates/teacher/dashboard.html (only `user`'s own courses)."""
    today = today or date.today()
    threshold = settings.low_attendance_threshold()

    courses = (Course.query.filter(Course.teacher_id == user.id)
               .options(*_course_options()).order_by(Course.code).all())
    ids = [c.id for c in courses]
    by_id = {c.id: c for c in courses}

    enrolled, sessions, rates, pending, corrections, at_risk = {}, [], {}, [], [], []
    if ids:
        enrolled = dict(db.session.query(Enrollment.course_id, func.count(Enrollment.id))
                        .filter(Enrollment.course_id.in_(ids)).group_by(Enrollment.course_id).all())

        # Today's sessions (at most one per course) first, then other still-open sessions.
        is_today = case((AttendanceSession.date == today, 0), else_=1)
        is_ended = case((AttendanceSession.end_time.is_(None), 0), else_=1)
        sessions = (AttendanceSession.query
                    .filter(AttendanceSession.course_id.in_(ids),
                            or_(AttendanceSession.date == today, AttendanceSession.end_time.is_(None)))
                    .order_by(is_today, is_ended, AttendanceSession.date.desc(), AttendanceSession.id.desc())
                    .limit(len(ids) + EXTRA_SESSION_ROWS).all())
        rates = attendance.course_session_rates(session_ids=[s.id for s in sessions])

        # Uncertain face matches the teacher has not confirmed or rejected, in open sessions.
        pending = (db.session.query(AttendanceSession, func.count(RecognitionEvent.id))
                   .join(RecognitionEvent, RecognitionEvent.session_id == AttendanceSession.id)
                   .filter(AttendanceSession.course_id.in_(ids), AttendanceSession.end_time.is_(None),
                           RecognitionEvent.outcome == 'uncertain', RecognitionEvent.resolution.is_(None))
                   .group_by(AttendanceSession.id)
                   .order_by(AttendanceSession.date.desc())
                   .limit(PENDING_REVIEW_LIMIT).all())

        # Corrections (changes with a reason, M2-S4) in the teacher's courses, newest first.
        corrections = (db.session.query(AttendanceChange, AttendanceSession, User)
                       .join(AttendanceRecord, AttendanceRecord.id == AttendanceChange.record_id)
                       .join(AttendanceSession, AttendanceSession.id == AttendanceRecord.session_id)
                       .join(User, User.id == AttendanceRecord.student_id)
                       .filter(AttendanceSession.course_id.in_(ids), AttendanceChange.reason.isnot(None))
                       .order_by(AttendanceChange.changed_at.desc(), AttendanceChange.id.desc())
                       .limit(CORRECTIONS_LIMIT).all())

        at_risk = attendance.at_risk(ids, limit=AT_RISK_LIMIT)

    session_rows = [{'session': s, 'course': by_id.get(s.course_id), 'active': s.end_time is None,
                     'is_today': s.date == today, 'rate': rates.get(s.id, {})} for s in sessions]
    today_by_course = {row['session'].course_id: row['session'] for row in session_rows if row['is_today']}

    return {
        'courses': [{'course': c, 'students': enrolled.get(c.id, 0), 'today_session': today_by_course.get(c.id)}
                    for c in courses],
        'total_students': sum(enrolled.values()),
        'active_sessions': [row for row in session_rows if row['active']],
        'today_sessions': [row for row in session_rows if row['is_today']],
        'pending_reviews': [{'session': s, 'course': by_id.get(s.course_id), 'count': n} for s, n in pending],
        'corrections': [{'change': ch, 'session': s, 'course': by_id.get(s.course_id), 'student': st,
                         'changed_at': as_utc(ch.changed_at)} for ch, s, st in corrections],
        'at_risk': at_risk,
        'at_risk_limit': AT_RISK_LIMIT,
        'threshold': threshold,
        'chart_data': attendance.teacher_chart(courses) if courses else [],
        'today': today,
    }


# ---------------------------------------------------------------- admin

def admin_view(roles, window_days, today=None):
    """Context for templates/admin/dashboard.html (institution-wide figures)."""
    today = today or date.today()

    # Users by role and active state, in one grouped query.
    counts = {role: {'active': 0, 'inactive': 0} for role in roles}
    for role, is_active, n in (db.session.query(User.role, User.is_active, func.count(User.id))
                               .group_by(User.role, User.is_active).all()):
        bucket = counts.setdefault(role, {'active': 0, 'inactive': 0})
        bucket['active' if is_active else 'inactive'] += n
    total_users = sum(c['active'] + c['inactive'] for c in counts.values())

    # Course and session totals in one round trip.
    course_total, sessions_today, open_today = db.session.query(
        select(func.count(Course.id)).scalar_subquery(),
        select(func.count(AttendanceSession.id)).where(AttendanceSession.date == today).scalar_subquery(),
        select(func.count(AttendanceSession.id)).where(AttendanceSession.date == today,
                                                       AttendanceSession.end_time.is_(None)).scalar_subquery(),
    ).one()

    # Shared policy (M2-S6); None when there is nothing to measure.
    attendance_pct, _, eligible = attendance.overall_rate(today - timedelta(days=window_days), today)

    audit_rows = [{'entry': entry, 'actor': username, 'created_at': as_utc(entry.created_at)}
                  for entry, username in (db.session.query(AuditLog, User.username)
                                          .outerjoin(User, User.id == AuditLog.actor_id)
                                          .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
                                          .limit(AUDIT_LIMIT).all())]

    context = {
        'counts': counts,
        'roles': roles,
        'stats': {
            'total_users': total_users,
            'courses': course_total,
            'sessions_today': sessions_today,
            'open_today': open_today,
            'attendance_pct': attendance_pct,
            'attendance_records': eligible,
            'window_days': window_days,
        },
        'current_term': Term.query.options(joinedload(Term.academic_year)).filter_by(is_current=True).first(),
        'audit_rows': audit_rows,
        'at_risk': attendance.at_risk(limit=AT_RISK_LIMIT),
        'at_risk_limit': AT_RISK_LIMIT,
        'threshold': settings.low_attendance_threshold(),
        'manage_links': [link for link in _ADMIN_LINKS if has_endpoint(link[0])],
        'has_endpoint': has_endpoint,
    }
    # Last: its guarded queries may fail (e.g. a missing table) without affecting the ones above.
    context['face_panel'] = _admin_face_panel()
    return context


# (endpoint, label, icon); only registered endpoints are shown.
_ADMIN_LINKS = (
    ('admin.users', 'Users', 'people'),
    ('admin.courses', 'Courses', 'book'),
    ('admin.academic', 'Academic years & terms', 'calendar3'),
    ('admin.classrooms', 'Classrooms', 'door-open'),
    ('admin.settings', 'Attendance policy', 'sliders'),
    ('admin.audit_log', 'Activity log', 'card-checklist'),
    ('admin.system', 'System', 'gear'),
    ('admin.face_eval', 'Face evaluation', 'person-bounding-box'),
)


def _admin_face_panel():
    """Face subsystem status: availability, models, enrollment counts, evaluation state.

    Never raises; never reports an accuracy figure.
    """
    panel = {'available': False, 'message': 'Could not check whether face attendance is working.', 'models': {},
             'enrolled_users': None, 'active_consents': None, 'evaluated': False}
    try:
        import face
        from face.models import resolve_models_dir, verify_models
        status = face.status()
        panel['available'], panel['message'] = status.available, status.message
        panel['models'] = verify_models(resolve_models_dir(current_app))
    except Exception:  # face status must never break the dashboard
        logger.exception("Could not read face subsystem status")

    try:
        enrolled, consents, evaluated = db.session.query(
            select(func.count(func.distinct(FaceTemplate.user_id))).scalar_subquery(),
            select(func.count(BiometricConsent.id)).where(BiometricConsent.withdrawn_at.is_(None),
                                                          BiometricConsent.notice_version
                                                          == face_enrollment.NOTICE_VERSION).scalar_subquery(),
            # Guarded: only "is there a stored evaluation", never its numbers.
            select(func.count(Setting.key)).where(Setting.key.like(FACE_EVAL_SETTING_PREFIX + '%'))
            .scalar_subquery(),
        ).one()
        panel.update(enrolled_users=enrolled, active_consents=consents, evaluated=bool(evaluated))
    except SQLAlchemyError:
        logger.exception("Could not count face enrollments")
    return panel
