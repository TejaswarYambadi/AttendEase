"""The one definition of attendance % (M2-S6). Every page, report, CSV and chart uses it.

Policy
------
- A session counts for a student (is *eligible*) when the student is currently
  enrolled in the session's course and the session date is on or after the
  day they enrolled (`Enrollment.enrolled_at`, stored in UTC; legacy rows with
  no date count every session).
- Records of students who are no longer enrolled stay in the database but are
  excluded from every figure.
- Attended = status 'present', plus 'late' when the admin setting
  `late_counts_as_present` is on (the default).
- An eligible session with no record for the student counts as not attended.
- % = attended / eligible * 100, rounded to one decimal place in `_round1`
  only. It is None (shown as "—") when there is no eligible session.

All queries are grouped aggregates: the query count does not grow with the
number of students or sessions.
"""
from dataclasses import dataclass

from sqlalchemy import and_, case, func, or_

from extensions import db
from models import AttendanceRecord, AttendanceSession, Course, Enrollment, User
from services import settings

NO_VALUE = '\u2014'  # "—", shown for a None percentage


def _round1(value):
    """The single rounding point for every attendance percentage."""
    return round(value, 1)


def percentage(attended, eligible):
    """attended / eligible as a % rounded to 0.1, or None when eligible is 0."""
    if not eligible:
        return None
    return _round1(attended * 100.0 / eligible)


def average(values):
    """Mean of the non-None percentages, rounded like every other %; None when there are none."""
    present = [v for v in values if v is not None]
    if not present:
        return None
    return _round1(sum(present) / len(present))


def format_pct(value):
    """'75.0%' or '—' (templates: the `pct` filter; CSV export)."""
    return NO_VALUE if value is None else f'{value}%'


def band(value, threshold=None):
    """'none' | 'high' (at or above the threshold) | 'medium' (50 up to the threshold) | 'low'."""
    if value is None:
        return 'none'
    threshold = settings.low_attendance_threshold() if threshold is None else threshold
    if value >= threshold:
        return 'high'
    if value >= 50:
        return 'medium'
    return 'low'


_BADGE = {'none': 'bg-secondary', 'high': 'bg-success', 'medium': 'bg-warning', 'low': 'bg-danger'}


def badge_class(value):
    """Bootstrap colour class for a percentage badge or progress bar."""
    return _BADGE[band(value)]


@dataclass(frozen=True)
class Stats:
    """Counts over the eligible sessions of one student in one course."""
    eligible: int = 0
    present: int = 0
    late: int = 0
    late_counts: bool = True

    @property
    def absent(self):
        # Absent marks plus eligible sessions with no record.
        return self.eligible - self.present - self.late

    @property
    def attended(self):
        return self.present + (self.late if self.late_counts else 0)

    @property
    def percentage(self):
        return percentage(self.attended, self.eligible)


def _attended_expr(late_counts):
    statuses = ('present', 'late') if late_counts else ('present',)
    return func.coalesce(func.sum(case((AttendanceRecord.status.in_(statuses), 1), else_=0)), 0)


def _status_sum(status):
    return func.coalesce(func.sum(case((AttendanceRecord.status == status, 1), else_=0)), 0)


def _session_on_or_after_enrollment():
    """SQL condition: the session date is on or after the enrollment day."""
    # func.date gives 'YYYY-MM-DD' on SQLite (compared as text with the stored
    # date) and a DATE on PostgreSQL.
    return or_(Enrollment.enrolled_at.is_(None),
               AttendanceSession.date >= func.date(Enrollment.enrolled_at))


def _session_window(date_from=None, date_to=None):
    conditions = []
    if date_from is not None:
        conditions.append(AttendanceSession.date >= date_from)
    if date_to is not None:
        conditions.append(AttendanceSession.date <= date_to)
    return conditions


def _pairs_query(*columns, date_from=None, date_to=None):
    """Enrollment -> its eligible sessions (outer) -> the student's record there (outer)."""
    return (db.session.query(*columns)
            .select_from(Enrollment)
            .join(Course, Course.id == Enrollment.course_id)  # skips orphan enrollments
            .outerjoin(AttendanceSession, and_(AttendanceSession.course_id == Enrollment.course_id,
                                               _session_on_or_after_enrollment(),
                                               *_session_window(date_from, date_to)))
            .outerjoin(AttendanceRecord, and_(AttendanceRecord.session_id == AttendanceSession.id,
                                              AttendanceRecord.student_id == Enrollment.student_id)))


def stats_by_enrollment(course_ids=None, student_id=None, date_from=None, date_to=None):
    """{(course_id, student_id): Stats} for every matching current enrollment (one query).

    date_from/date_to (inclusive) narrow the eligible sessions to a session-date window (M4-S4 report filters).
    """
    late_counts = settings.late_counts_as_present()
    query = _pairs_query(Enrollment.course_id, Enrollment.student_id,
                         func.count(AttendanceSession.id), _status_sum('present'), _status_sum('late'),
                         date_from=date_from, date_to=date_to)
    if course_ids is not None:
        course_ids = list(course_ids)
        if not course_ids:
            return {}
        query = query.filter(Enrollment.course_id.in_(course_ids))
    if student_id is not None:
        query = query.filter(Enrollment.student_id == student_id)
    rows = query.group_by(Enrollment.course_id, Enrollment.student_id).all()
    return {(course_id, sid): Stats(int(eligible), int(present), int(late), late_counts)
            for course_id, sid, eligible, present, late in rows}


def student_course_stats(student_id, course_id):
    """Stats of one student in one course; empty Stats (percentage None) when not enrolled."""
    found = stats_by_enrollment([course_id], student_id).get((course_id, student_id))
    return found or Stats(late_counts=settings.late_counts_as_present())


def student_stats(student_id):
    """{course_id: Stats} for every course the student is enrolled in."""
    return {course_id: s for (course_id, _), s in stats_by_enrollment(student_id=student_id).items()}


def course_student_table(course_id, date_from=None, date_to=None):
    """Per-student rows for one course: enrolled students only, in enrollment order.

    Each row: {'student', 'enrollment', 'stats', 'percentage'}. Two queries.
    date_from/date_to (inclusive) limit the counted sessions to that window.
    """
    stats = stats_by_enrollment([course_id], date_from=date_from, date_to=date_to)
    empty = Stats(late_counts=settings.late_counts_as_present())
    rows = []
    for enrollment, student in (db.session.query(Enrollment, User)
                                .join(User, User.id == Enrollment.student_id)
                                .filter(Enrollment.course_id == course_id)
                                .order_by(Enrollment.id).all()):
        s = stats.get((course_id, student.id), empty)
        rows.append({'student': student, 'enrollment': enrollment, 'stats': s, 'percentage': s.percentage})
    return rows


def course_rates(course_ids, date_from=None, date_to=None):
    """{course_id: (attended, eligible)} summed over every enrolled student (one query).

    course_ids=None means every course (the admin overview).
    """
    late_counts = settings.late_counts_as_present()
    query = _pairs_query(Enrollment.course_id, func.count(AttendanceSession.id), _attended_expr(late_counts),
                         date_from=date_from, date_to=date_to)
    if course_ids is not None:
        course_ids = list(course_ids)
        if not course_ids:
            return {}
        query = query.filter(Enrollment.course_id.in_(course_ids))
    rows = query.group_by(Enrollment.course_id).all()
    return {course_id: (int(attended), int(eligible)) for course_id, eligible, attended in rows}


def overall_rate(date_from=None, date_to=None):
    """(percentage, attended, eligible) over every course, optionally for a session-date window."""
    totals = course_rates(None, date_from, date_to).values()
    attended = sum(a for a, _ in totals)
    eligible = sum(e for _, e in totals)
    return percentage(attended, eligible), attended, eligible


def teacher_chart(courses):
    """Chart rows [{'code', 'name', 'rate'}] for the teacher dashboard; rate None = no data."""
    rates = course_rates([c.id for c in courses])
    return [{'code': c.code, 'name': c.name, 'rate': percentage(*rates.get(c.id, (0, 0)))} for c in courses]


def course_session_rates(course_id=None, session_ids=None):
    """{session_id: {'attended', 'eligible', 'rate'}} over the students eligible for each session.

    Pass a course id (all its sessions) or a list of session ids. One query.
    """
    late_counts = settings.late_counts_as_present()
    query = (db.session.query(AttendanceSession.id, func.count(Enrollment.id), _attended_expr(late_counts))
             .select_from(AttendanceSession)
             .outerjoin(Enrollment, and_(Enrollment.course_id == AttendanceSession.course_id,
                                         _session_on_or_after_enrollment()))
             .outerjoin(AttendanceRecord, and_(AttendanceRecord.session_id == AttendanceSession.id,
                                               AttendanceRecord.student_id == Enrollment.student_id)))
    if session_ids is not None:
        session_ids = list(session_ids)
        if not session_ids:
            return {}
        query = query.filter(AttendanceSession.id.in_(session_ids))
    elif course_id is not None:
        query = query.filter(AttendanceSession.course_id == course_id)
    else:
        raise ValueError('course_id or session_ids is required')
    result = {}
    for session_id, eligible, attended in query.group_by(AttendanceSession.id).all():
        eligible, attended = int(eligible), int(attended)
        result[session_id] = {'attended': attended, 'eligible': eligible, 'rate': percentage(attended, eligible)}
    return result


def at_risk(course_ids=None, limit=None):
    """Enrolled students below the low-attendance threshold, lowest % first.

    Rows: {'student', 'course', 'percentage', 'stats'}. Students with no
    eligible session are not at risk. course_ids=None means every course.
    """
    threshold = settings.low_attendance_threshold()
    stats = stats_by_enrollment(course_ids)
    low = [(key, s) for key, s in stats.items() if s.percentage is not None and s.percentage < threshold]
    if not low:
        return []
    low.sort(key=lambda item: (item[1].percentage, item[0]))
    if limit is not None:
        low = low[:limit]
    students = {u.id: u for u in User.query.filter(User.id.in_({sid for (_, sid), _ in low})).all()}
    courses = {c.id: c for c in Course.query.filter(Course.id.in_({cid for (cid, _), _ in low})).all()}
    rows = []
    for (course_id, student_id), s in low:
        if student_id in students and course_id in courses:
            rows.append({'student': students[student_id], 'course': courses[course_id],
                         'percentage': s.percentage, 'stats': s})
    return rows


def init_app(app):
    """Template helpers: `{{ value|pct }}`, `pct_class(value)`, `pct_band(value)`, `pct_threshold()`."""
    app.add_template_filter(format_pct, 'pct')
    app.add_template_global(badge_class, 'pct_class')
    app.add_template_global(band, 'pct_band')
    app.add_template_filter(band, 'pct_band')  # also usable as `value|pct_band` (M4-S4)
    app.add_template_global(settings.low_attendance_threshold, 'pct_threshold')
