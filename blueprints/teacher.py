"""Teacher pages: dashboard, courses, students, attendance sessions and reports."""
import csv
import logging
from datetime import datetime, date
from io import BytesIO, StringIO

from flask import Blueprint, flash, jsonify, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import joinedload

import face
from extensions import db
from models import (AttendanceChange, AttendanceRecord, AttendanceSession, Classroom, Course, Enrollment,
                    RecognitionEvent, Term, User, as_utc, utcnow)
from services import attendance as attendance_service
from services import dashboards
from services import face_enrollment
from services import face_recognition
from services import notifications as notification_service
from services import settings as attendance_settings
from utils import audit
from utils.decorators import teacher_required
from utils.http import _csv_safe, _invalid_body, _json_body, _parse_int, _term_filter_arg, _wants_json

logger = logging.getLogger(__name__)

bp = Blueprint('teacher', __name__)

# Corrections in an ended session need a reason of at most this many characters (M2-S4).
REASON_MAX = 500
# Record sources a face mark never overrides (D1): the teacher's own marks.
TEACHER_MARK_SOURCES = ('manual', 'manual-confirmed')


@bp.route('/teacher/dashboard')
@login_required
@teacher_required
def teacher_dashboard():
    # View-model (M4-S2): only this teacher's courses, sessions and students, bounded queries.
    return render_template('teacher/dashboard.html', **dashboards.teacher_view(current_user))

def _resolve_choice(model, raw, label, keep_id=None):
    """Validate a term/classroom id picked in a course form.

    Returns (obj_or_None, error_or_None). Blank means "none". Only available
    (non-archived) items may be picked, except `keep_id`: the course's existing
    link, which stays valid when it is archived later so edits still save.
    """
    raw = (raw or '').strip()
    if not raw:
        return None, None
    obj_id = _parse_int(raw)
    obj = db.session.get(model, obj_id) if obj_id else None
    if obj is None:
        return None, f'Choose a valid {label}.'
    if obj.id != keep_id:
        available = obj.is_available if isinstance(obj, Term) else not obj.is_archived
        if not available:
            return None, f'That {label} is archived; choose another.'
    return obj, None


def _course_form_choices():
    """Active terms and classrooms for the course forms, plus the default (current) term."""
    current = Term.current()
    return {
        'terms': Term.available_query().all(),
        'classrooms': Classroom.available_query().all(),
        'default_term_id': current.id if current and current.is_available else None,
    }


@bp.route('/teacher/courses', methods=['GET', 'POST'])
@login_required
@teacher_required
def course_management():
    if request.method == 'POST':
        name = (request.form.get('name') or '').strip()
        code = (request.form.get('code') or '').strip()
        description = request.form.get('description')
        term, term_error = _resolve_choice(Term, request.form.get('term_id'), 'term')
        room, room_error = _resolve_choice(Classroom, request.form.get('classroom_id'), 'classroom')

        # Validate form data
        if not all([name, code]):
            flash('Please enter a course name and code.', 'danger')
        elif term_error or room_error:
            for message in (term_error, room_error):
                if message:
                    flash(message, 'danger')
        else:
            # Check if course code already exists
            existing_course = Course.query.filter_by(code=code).first()
            if existing_course:
                flash('Another course already uses this code.', 'danger')
            else:
                # Create new course
                new_course = Course(
                    name=name,
                    code=code,
                    description=description,
                    teacher_id=current_user.id,
                    term_id=term.id if term else None,
                    classroom_id=room.id if room else None,
                )

                try:
                    db.session.add(new_course)
                    db.session.flush()  # assigns new_course.id for the audit row
                    audit.record('course.create', current_user.id, 'course', new_course.id, code=code)
                    db.session.commit()
                except IntegrityError:
                    # Another course took the same code between the check and the commit.
                    db.session.rollback()
                    flash('Another course already uses this code.', 'danger')
                except SQLAlchemyError:
                    db.session.rollback()
                    logger.exception("Error creating course %s", code)
                    flash('Could not create the course. Please try again.', 'danger')
                else:
                    flash('Course created.', 'success')
                    return redirect(url_for('teacher.course_management'))

    term_filter = _term_filter_arg()
    query = (Course.query.filter_by(teacher_id=current_user.id)
             .options(joinedload(Course.term).joinedload(Term.academic_year), joinedload(Course.classroom)))
    courses = Course.filter_by_term(query, term_filter).all()

    # Get enrollment counts for each course
    course_data = []
    for course in courses:
        enrollment_count = Enrollment.query.filter_by(course_id=course.id).count()
        session_count = AttendanceSession.query.filter_by(course_id=course.id).count()

        course_data.append({
            'course': course,
            'enrollment_count': enrollment_count,
            'session_count': session_count
        })

    return render_template('teacher/course_management.html', course_data=course_data,
                           term_filter=term_filter, all_terms=Term.all_ordered(),
                           **_course_form_choices())

@bp.route('/teacher/course/<int:course_id>/delete', methods=['POST'])
@login_required
@teacher_required
def delete_course(course_id):
    course = Course.query.get_or_404(course_id)
    
    # Ensure the teacher owns this course
    if course.teacher_id != current_user.id:
        flash('You can only delete your own courses.', 'danger')
        return redirect(url_for('teacher.course_management'))
    
    # Delete the course (sessions, records and their change history cascade).
    audit.record('course.delete', current_user.id, 'course', course.id, code=course.code, name=course.name)
    student_ids = [e.student_id for e in Enrollment.query.filter_by(course_id=course.id).all()]
    notification_service.course_deleted(student_ids, course.code, course.name)
    try:
        db.session.delete(course)
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("Error deleting course %s", course_id)
        flash('Could not delete the course. Please try again.', 'danger')
        return redirect(url_for('teacher.course_management'))

    flash('Course deleted.', 'success')
    return redirect(url_for('teacher.course_management'))

@bp.route('/teacher/course/<int:course_id>/edit', methods=['GET', 'POST'])
@login_required
@teacher_required
def edit_course(course_id):
    course = Course.query.get_or_404(course_id)
    
    # Ensure the teacher owns this course
    if course.teacher_id != current_user.id:
        flash('You can only edit your own courses.', 'danger')
        return redirect(url_for('teacher.course_management'))
    
    # Values shown in the form: the stored course on GET, the submitted values
    # when a POST fails so the teacher does not lose their edits.
    form = {
        'name': course.name,
        'code': course.code,
        'description': course.description or '',
        'term_id': course.term_id,
        'classroom_id': course.classroom_id,
    }

    if request.method == 'POST':
        name = (request.form.get('name') or '').strip()
        code = (request.form.get('code') or '').strip()
        description = request.form.get('description') or ''
        # A form without the field (an older client) leaves the link unchanged.
        term, term_error = (_resolve_choice(Term, request.form.get('term_id'), 'term', keep_id=course.term_id)
                            if 'term_id' in request.form else (course.term, None))
        room, room_error = (_resolve_choice(Classroom, request.form.get('classroom_id'), 'classroom',
                                            keep_id=course.classroom_id)
                            if 'classroom_id' in request.form else (course.classroom, None))
        form = {'name': name, 'code': code, 'description': description,
                'term_id': _parse_int(request.form.get('term_id')),
                'classroom_id': _parse_int(request.form.get('classroom_id'))}

        # Validate form data
        if not all([name, code]):
            flash('Please enter a course name and code.', 'danger')
        elif term_error or room_error:
            for message in (term_error, room_error):
                if message:
                    flash(message, 'danger')
        else:
            # Check if updated code already exists for another course
            existing_course = Course.query.filter(
                Course.code == code,
                Course.id != course_id
            ).first()

            if existing_course:
                flash('Another course already uses this code.', 'danger')
            else:
                # Update course
                new_values = {'name': name, 'code': code, 'description': description,
                              'term_id': term.id if term else None,
                              'classroom_id': room.id if room else None}
                # `or None` so a NULL and an empty description count as equal.
                changed = [f for f, v in new_values.items() if (getattr(course, f) or None) != (v or None)]
                course.name = name
                course.code = code
                course.description = description
                course.term_id = term.id if term else None
                course.classroom_id = room.id if room else None
                if changed:
                    audit.record('course.update', current_user.id, 'course', course.id, fields=changed)
                    notification_service.course_updated(
                        [e.student_id for e in Enrollment.query.filter_by(course_id=course.id).all()], course)

                try:
                    db.session.commit()
                except IntegrityError:
                    # Another course took the same code between the check and the commit.
                    db.session.rollback()
                    flash('Another course already uses this code.', 'danger')
                except SQLAlchemyError:
                    db.session.rollback()
                    logger.exception("Error updating course %s", course_id)
                    flash('Could not update the course. Please try again.', 'danger')
                else:
                    flash('Course saved.', 'success')
                    return redirect(url_for('teacher.course_management'))

    return render_template('teacher/course_edit.html', course=course, form=form, **_course_form_choices())

@bp.route('/teacher/course/<int:course_id>/students')
@login_required
@teacher_required
def course_students(course_id):
    course = Course.query.get_or_404(course_id)
    
    # Ensure the teacher owns this course
    if course.teacher_id != current_user.id:
        flash('You can only open your own courses.', 'danger')
        return redirect(url_for('teacher.course_management'))
    
    # Enrolled students with their policy percentage (M2-S6), in two queries.
    students_data = []
    rows = attendance_service.course_student_table(course_id)
    # Face engine v2 enrollment flag only (M3-S2), in one query; teachers see yes/no, nothing more.
    enrolled_ids = face_enrollment.enrolled_user_ids([row['student'].id for row in rows])
    for row in rows:
        student = row['student']
        students_data.append({
            'student': student,
            'enrollment_date': row['enrollment'].enrolled_at,
            'attendance_percentage': row['percentage'],
            'face_registered': student.id in enrolled_ids
        })

    return render_template('teacher/students.html',
                          course=course,
                          students_data=students_data)

@bp.route('/teacher/course/<int:course_id>/student/<int:student_id>/remove', methods=['POST'])
@login_required
@teacher_required
def remove_student(course_id, student_id):
    course = Course.query.get_or_404(course_id)
    
    # Ensure the teacher owns this course
    if course.teacher_id != current_user.id:
        flash('You can only change your own courses.', 'danger')
        return redirect(url_for('teacher.course_management'))
    
    # Find the enrollment
    enrollment = Enrollment.query.filter_by(
        course_id=course_id,
        student_id=student_id
    ).first_or_404()
    
    # Delete the enrollment and tell the student, in one commit.
    try:
        db.session.delete(enrollment)
        notification_service.student_removed(student_id, course)
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("Error removing student %s from course %s", student_id, course_id)
        flash('Could not remove the student. Please try again.', 'danger')
        return redirect(url_for('teacher.course_students', course_id=course_id))

    flash('Student removed from the course.', 'success')
    return redirect(url_for('teacher.course_students', course_id=course_id))

@bp.route('/teacher/course/<int:course_id>/attendance')
@login_required
@teacher_required
def course_attendance(course_id):
    course = Course.query.get_or_404(course_id)
    
    # Ensure the teacher owns this course
    if course.teacher_id != current_user.id:
        flash('You can only open your own courses.', 'danger')
        return redirect(url_for('teacher.course_management'))
    
    # Get all attendance sessions
    sessions = AttendanceSession.query.filter_by(course_id=course_id).order_by(
        AttendanceSession.date.desc()).all()
    
    # Per-session rates over the currently enrolled students eligible for it (M2-S6).
    rates = attendance_service.course_session_rates(course_id=course_id)
    sessions_data = []
    for session in sessions:
        rate = rates.get(session.id, {'attended': 0, 'eligible': 0, 'rate': None})
        sessions_data.append({
            'session': session,
            'present_count': rate['attended'],
            'total_students': rate['eligible'],
            'attendance_rate': rate['rate'],
        })
    
    return render_template('teacher/attendance.html',
                          course=course,
                          sessions_data=sessions_data,
                          today=date.today().isoformat())

@bp.route('/teacher/course/<int:course_id>/new-session', methods=['POST'])
@login_required
@teacher_required
def new_attendance_session(course_id):
    course = Course.query.get_or_404(course_id)
    
    # Ensure the teacher owns this course
    if course.teacher_id != current_user.id:
        flash('You can only change your own courses.', 'danger')
        return redirect(url_for('teacher.course_management'))
    
    try:
        session_date = datetime.strptime(request.form.get('date') or '', '%Y-%m-%d').date()
    except ValueError:
        flash('Please choose a valid date for the class.', 'danger')
        return redirect(url_for('teacher.course_attendance', course_id=course_id))

    # Check if a session already exists for this date
    existing_session = AttendanceSession.query.filter_by(
        course_id=course_id,
        date=session_date
    ).first()

    if existing_session:
        flash('There is already a class on this date.', 'warning')
        return redirect(url_for('teacher.course_attendance', course_id=course_id))

    # The session and its records are written in one transaction: either all of
    # them exist afterwards or none do.
    try:
        new_session = AttendanceSession(
            course_id=course_id,
            date=session_date,
            start_time=datetime.now().time()
        )
        db.session.add(new_session)
        db.session.flush()  # assigns new_session.id without committing

        # Initialize attendance records for all enrolled students (as absent by default)
        # (Initial 'absent' records are not attendance changes; no AttendanceChange rows.)
        enrollments = Enrollment.query.filter_by(course_id=course_id).all()
        for enrollment in enrollments:
            db.session.add(AttendanceRecord(
                session_id=new_session.id,
                student_id=enrollment.student_id,
                status='absent'
            ))
        audit.record('session.create', current_user.id, 'attendance_session', new_session.id,
                     course_id=course_id, date=session_date.isoformat(), records=len(enrollments))
        notification_service.class_started([e.student_id for e in enrollments], course, session_date)

        db.session.commit()
    except IntegrityError:
        # A concurrent request created the same (course, date) session.
        db.session.rollback()
        logger.warning("Duplicate attendance session for course %s on %s", course_id, session_date)
        flash('There is already a class on this date.', 'warning')
        return redirect(url_for('teacher.course_attendance', course_id=course_id))
    except Exception:
        db.session.rollback()
        logger.exception("Error creating attendance session for course %s", course_id)
        flash('Could not start the class. Please try again.', 'danger')
        return redirect(url_for('teacher.course_attendance', course_id=course_id))

    flash('Class started. You can take attendance now.', 'success')
    return redirect(url_for('teacher.take_attendance', session_id=new_session.id))

@bp.route('/teacher/session/<int:session_id>/take-attendance')
@login_required
@teacher_required
def take_attendance(session_id):
    session = AttendanceSession.query.get_or_404(session_id)
    course = Course.query.get_or_404(session.course_id)
    
    # Ensure the teacher owns this course
    if course.teacher_id != current_user.id:
        flash('You can only open classes of your own courses.', 'danger')
        return redirect(url_for('teacher.course_management'))
    
    # Get all enrolled students
    enrollments = Enrollment.query.filter_by(course_id=course.id).all()
    
    # Get existing attendance records
    records = AttendanceRecord.query.filter_by(session_id=session_id).all()
    records_dict = {record.student_id: record for record in records}
    
    # Prepare students data. has_face = face engine v2 enrollment (M3-S2), one query.
    enrolled_ids = face_enrollment.enrolled_user_ids([e.student_id for e in enrollments])
    students_data = []
    for enrollment in enrollments:
        student = db.session.get(User, enrollment.student_id)
        if student is None:
            logger.warning("Skipping orphan enrollment %s (student %s missing)",
                           enrollment.id, enrollment.student_id)
            continue
        record = records_dict.get(student.id)
        
        students_data.append({
            'student': student,
            'record': record,
            'has_face': student.id in enrolled_ids
        })
    
    # Face recognition needs the key and verified models (M3-S3); manual marking never does.
    face_available = session.end_time is None and face.status().available
    return render_template('teacher/attendance.html',
                          course=course,
                          session=session,
                          students_data=students_data,
                          take_attendance=True,
                          face_available=face_available,
                          face_unavailable_message=face_recognition.UNAVAILABLE_MESSAGE)

@bp.route('/teacher/session/<int:session_id>/end', methods=['POST'])
@login_required
@teacher_required
def end_attendance_session(session_id):
    session = AttendanceSession.query.get_or_404(session_id)
    course = Course.query.get_or_404(session.course_id)

    # Ensure the teacher owns this course
    if course.teacher_id != current_user.id:
        flash('You can only change classes of your own courses.', 'danger')
        return redirect(url_for('teacher.course_management'))

    if session.end_time is not None:
        flash('This class has already ended.', 'info')
        return redirect(url_for('teacher.course_attendance', course_id=course.id))

    try:
        # Local time, consistent with start_time set in new_attendance_session.
        # Conditional UPDATE: only the request that actually ends the session
        # continues, so low-attendance notifications go out once per session end.
        ended = (AttendanceSession.query
                 .filter(AttendanceSession.id == session.id, AttendanceSession.end_time.is_(None))
                 .update({AttendanceSession.end_time: datetime.now().time()}))
        if ended != 1:
            db.session.rollback()
            flash('This class has already ended.', 'info')
            return redirect(url_for('teacher.course_attendance', course_id=course.id))
        # M2-S6: notify every enrolled student now below the threshold (same transaction).
        notified = notification_service.notify_low_attendance(course, url_for('student.student_attendance'))
        audit.record('session.end', current_user.id, 'attendance_session', session.id,
                     course_id=course.id, date=session.date.isoformat(), low_attendance_notified=notified)
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception("Error ending attendance session %s", session_id)
        flash('Could not end the class. Please try again.', 'danger')
        return redirect(url_for('teacher.take_attendance', session_id=session_id))

    # Recognition is closed for this session: drop its decrypted templates (M3-S3).
    face_recognition.invalidate_session(session.id)
    flash('Class ended.', 'success')
    return redirect(url_for('teacher.course_attendance', course_id=course.id))

@bp.route('/teacher/session/<int:session_id>/delete', methods=['POST'])
@login_required
@teacher_required
def delete_attendance_session(session_id):
    session = AttendanceSession.query.get_or_404(session_id)
    course = Course.query.get_or_404(session.course_id)

    # Ensure the teacher owns this course
    if course.teacher_id != current_user.id:
        flash('You can only delete classes of your own courses.', 'danger')
        return redirect(url_for('teacher.course_management'))

    course_id = course.id
    try:
        # The ORM cascade (AttendanceSession.records, delete-orphan) removes the
        # records and their change history; the audit row keeps the deletion.
        audit.record('session.delete', current_user.id, 'attendance_session', session.id,
                     course_id=course_id, date=session.date.isoformat(), records=len(session.records))
        notification_service.class_deleted([r.student_id for r in session.records], course, session.date)
        db.session.delete(session)
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception("Error deleting attendance session %s", session_id)
        flash('Could not delete the class. Please try again.', 'danger')
        return redirect(url_for('teacher.course_attendance', course_id=course_id))

    face_recognition.invalidate_session(session_id)
    flash('Class deleted.', 'success')
    return redirect(url_for('teacher.course_attendance', course_id=course_id))

@bp.route('/teacher/session/<int:session_id>/mark-attendance', methods=['POST'])
@login_required
@teacher_required
def mark_attendance(session_id):
    """Manual mark of one student. JSON for the page script; a plain form POST
    (no-JS fallback, M4-S3) gets a flash message and a redirect back to the roster."""
    session = AttendanceSession.query.get_or_404(session_id)
    course = Course.query.get_or_404(session.course_id)
    wants_json = _wants_json()

    # Ensure the teacher owns this course
    if course.teacher_id != current_user.id:
        if not wants_json:
            flash('You can only change classes of your own courses.', 'danger')
            return redirect(url_for('teacher.course_management'))
        return jsonify({'success': False, 'message': 'You can only change classes of your own courses.'}), 403

    def fail(message, code=400, **extra):
        # Same validation for both clients; only the response shape differs.
        if not wants_json:
            flash(message, 'danger')
            return redirect(url_for('teacher.take_attendance', session_id=session_id))
        return jsonify({'success': False, 'message': message, **extra}), code

    if request.is_json:
        data = _json_body()
        if data is None:
            return _invalid_body()
    else:
        data = request.form
    student_id = _parse_int(data.get('student_id'))
    status = data.get('status')

    if student_id is None or status not in ('present', 'absent', 'late'):
        return fail('Something was wrong with that request. Please reload the page and try again.')

    # Optional reason; required (and capped) when correcting an ended session.
    raw_reason = data.get('reason')
    if raw_reason is not None and not isinstance(raw_reason, str):
        return fail('Something was wrong with that request. Please reload the page and try again.')
    reason = (raw_reason or '').strip()
    if len(reason) > REASON_MAX:
        return fail(f'Please keep the reason under {REASON_MAX} characters.')
    is_correction = session.end_time is not None
    if is_correction and not reason:
        return fail('This class has ended. Please give a reason for the change.', reason_required=True)

    # Verify student is enrolled in the course
    enrollment = Enrollment.query.filter_by(
        course_id=course.id,
        student_id=student_id
    ).first()

    if not enrollment:
        return fail('This student is not in this course.')

    # Update or create attendance record
    record = AttendanceRecord.query.filter_by(
        session_id=session_id,
        student_id=student_id
    ).first()
    
    old_status = record.status if record else None
    if record:
        record.status = status
        record.marked_by = 'manual'
        record.marked_at = datetime.now()
    else:
        record = AttendanceRecord(
            session_id=session_id,
            student_id=student_id,
            status=status,
            marked_by='manual'
        )
        db.session.add(record)

    # The record, its change row and the audit row share one commit.
    try:
        _log_attendance_change(record, old_status, 'manual', reason or None, is_correction)
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("Error marking attendance in session %s", session_id)
        return fail('Could not save the mark. Please try again.', 500)

    if not wants_json:
        student = db.session.get(User, student_id)
        name = student.display_name if student else 'The student'
        flash(f'{name} marked {status}.', 'success')
        return redirect(url_for('teacher.take_attendance', session_id=session_id,
                                _anchor=f'student-row-{student_id}'))
    return jsonify({'success': True, 'message': f'Marked {status}.',
                    'record_id': record.id, 'correction': is_correction})


@bp.route('/teacher/session/<int:session_id>/bulk-absent', methods=['POST'])
@login_required
@teacher_required
def bulk_mark_absent(session_id):
    """Mark every still-unmarked student of an active session absent (M4-S3).

    Unmarked = no record yet, or the default 'absent' record created with the
    session (marked_by 'system'; face matches only ever write 'present').
    Rows the teacher or a face match already set are untouched. Each changed
    record gets a manual AttendanceChange + audit row, all in one commit.
    JSON for the page script, flash + redirect for a plain form POST.
    """
    session = AttendanceSession.query.get_or_404(session_id)
    course = Course.query.get_or_404(session.course_id)
    wants_json = _wants_json()
    back = url_for('teacher.take_attendance', session_id=session_id)

    if course.teacher_id != current_user.id:
        if not wants_json:
            flash('You can only change classes of your own courses.', 'danger')
            return redirect(url_for('teacher.course_management'))
        return jsonify({'success': False, 'message': 'You can only change classes of your own courses.'}), 403
    if session.end_time is not None:
        # Corrections after the end go one by one, each with a reason (M2-S4).
        if not wants_json:
            flash('This class has ended. Change marks one at a time and give a reason.', 'warning')
            return redirect(back)
        return jsonify({'success': False, 'code': 'session_ended', 'message': 'This class has ended.'}), 409

    enrolled_ids = [sid for (sid,) in db.session.query(Enrollment.student_id)
                    .filter(Enrollment.course_id == course.id).all()]
    records = {r.student_id: r for r in AttendanceRecord.query.filter_by(session_id=session.id).all()}
    now = datetime.now()
    changed = {}  # student_id -> record
    try:
        for student_id in enrolled_ids:
            record = records.get(student_id)
            if record is None:
                record = AttendanceRecord(session_id=session.id, student_id=student_id,
                                          status='absent', marked_by='manual', marked_at=now)
                db.session.add(record)
                _log_attendance_change(record, None, 'manual', None, False)
                changed[student_id] = record
            elif record.status == 'absent' and record.marked_by == 'system':
                # Conditional UPDATE: skip the row if a mark landed since it was read.
                hit = (AttendanceRecord.query
                       .filter(AttendanceRecord.id == record.id, AttendanceRecord.status == 'absent',
                               AttendanceRecord.marked_by == 'system')
                       .update({AttendanceRecord.marked_by: 'manual', AttendanceRecord.marked_at: now},
                               synchronize_session=False))
                if hit == 1:
                    record.marked_by = 'manual'
                    _log_attendance_change(record, 'absent', 'manual', None, False)
                    changed[student_id] = record
        db.session.commit()
    except IntegrityError:
        # A concurrent mark created one of the records first.
        db.session.rollback()
        message = 'The student list changed. Please reload the page and try again.'
        if not wants_json:
            flash(message, 'warning')
            return redirect(back)
        return jsonify({'success': False, 'message': message}), 409
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("Error bulk-marking absent in session %s", session_id)
        if not wants_json:
            flash('Could not save the marks. Please try again.', 'danger')
            return redirect(back)
        return jsonify({'success': False, 'message': 'Could not save the marks. Please try again.'}), 500

    count = len(changed)
    message = (f'{count} student{"" if count == 1 else "s"} marked absent.' if count
               else 'Every student is already marked.')
    if not wants_json:
        flash(message, 'success' if count else 'info')
        return redirect(back)
    return jsonify({'success': True, 'count': count, 'message': message,
                    'records': [{'student_id': sid, 'record_id': rec.id} for sid, rec in changed.items()]})

@bp.route('/teacher/session/<int:session_id>/face-recognition', methods=['POST'])
@login_required
@teacher_required
def face_recognition_attendance(session_id):
    """Match one webcam frame against the course's v2-enrolled students (M3-S3).

    Answers 200 with an `outcome`: matched (marked present, or already_marked),
    uncertain (two candidates, nothing marked), no_match or quality (a hint).
    503 when face features are unavailable, 409 when the session has ended.
    Every outcome writes one RecognitionEvent (scores and ids only).
    """
    session = AttendanceSession.query.get_or_404(session_id)
    course = Course.query.get_or_404(session.course_id)

    # Ensure the teacher owns this course
    if course.teacher_id != current_user.id:
        return jsonify({'success': False, 'message': 'You can only change classes of your own courses.'}), 403

    # An ended session is read-only for face recognition; manual corrections
    # still go through mark_attendance.
    if session.end_time is not None:
        return jsonify({'success': False, 'code': 'session_ended', 'message': 'This class has ended.'}), 409

    data = _json_body()
    if data is None:
        return _invalid_body()
    image_data = data.get('image')

    if not image_data or not isinstance(image_data, str):
        return jsonify({'success': False, 'message': 'No picture was received from the camera. Please try again.'}), 400

    result = face_recognition.recognize(session.id, course.id, image_data)

    if result.outcome != 'matched':
        event = face_recognition.record_event(session.id, current_user.id, result)
        body = {'success': False, 'outcome': result.outcome, 'message': result.message,
                'event_id': _commit_event(event, session.id)}
        if result.outcome == 'quality':
            body['code'] = result.quality_code
        elif result.outcome == 'uncertain':
            body['confidence'] = 'uncertain'
            body['candidates'] = _candidates(result)
        elif result.outcome == 'unavailable':
            return jsonify(body), 503
        return jsonify(body)

    matched_student = db.session.get(User, result.best_user_id)
    if matched_student is None:  # deleted between the gallery load and now
        face_recognition.invalidate_session(session.id)
        return jsonify({'success': False, 'outcome': 'no_match',
                        'message': 'The camera isn\'t sure who this is. Please mark by hand.'})
    student_info = {'id': matched_student.id, 'name': matched_student.display_name}
    score = round(result.best_score, 3)

    record, already_marked, old_status = _stage_present(session.id, matched_student.id, 'system')
    event = face_recognition.record_event(session.id, current_user.id, result,
                                          outcome='already_marked' if already_marked else 'matched')
    # The record, its change row, the audit row and the event share one commit.
    try:
        if not already_marked:
            _log_attendance_change(record, old_status, 'system', None, False)
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("Error saving face attendance in session %s", session_id)
        return jsonify({'success': False, 'message': 'Could not save the mark. Please try again.'}), 500

    if already_marked:
        # A face mark never overrides a teacher's mark, and an existing present mark is not rewritten.
        return jsonify({
            'success': True, 'outcome': 'matched', 'confidence': 'high', 'score': score,
            'already_marked': True, 'status': record.status,
            'message': f'{matched_student.display_name} is already marked {record.status}.',
            'student': student_info, 'event_id': event.id,
        })
    return jsonify({
        'success': True, 'outcome': 'matched', 'confidence': 'high', 'score': score,
        'already_marked': False, 'status': 'present',
        'message': 'Student found and marked present.',
        'student': student_info, 'record_id': record.id, 'event_id': event.id,
    })


@bp.route('/teacher/session/<int:session_id>/face-confirm', methods=['POST'])
@login_required
@teacher_required
def face_confirm(session_id):
    """Resolve an uncertain recognition: confirm one of its two candidates, or reject (M3-S3).

    JSON: {event_id, decision: 'confirm' | 'reject', student_id (for confirm)}.
    A confirmation marks the student present with source 'manual-confirmed'
    (audited, with change history) unless the teacher already marked them or they
    are already present. The student must be one of that event's candidates, and
    the event must be recent and not yet resolved.
    """
    session = AttendanceSession.query.get_or_404(session_id)
    course = Course.query.get_or_404(session.course_id)
    if course.teacher_id != current_user.id:
        return jsonify({'success': False, 'message': 'You can only change classes of your own courses.'}), 403
    if session.end_time is not None:
        return jsonify({'success': False, 'code': 'session_ended', 'message': 'This class has ended.'}), 409

    data = _json_body()
    if data is None:
        return _invalid_body()
    decision = data.get('decision', 'confirm')
    event_id = _parse_int(data.get('event_id'))
    student_id = _parse_int(data.get('student_id'))
    if decision not in ('confirm', 'reject') or event_id is None or (decision == 'confirm' and student_id is None):
        return jsonify({'success': False, 'message': 'Something was wrong with that request. Please reload the page and try again.'}), 400

    event = db.session.get(RecognitionEvent, event_id)
    created = as_utc(event.created_at) if event is not None else None
    if (event is None or event.session_id != session.id or event.outcome != 'uncertain'
            or created is None or utcnow() - created > face_recognition.CONFIRM_WINDOW):
        return jsonify({'success': False, 'message': 'It is too late to confirm this match. '
                                                     'Please mark by hand.'}), 400
    candidates = {event.matched_user_id, event.runner_up_user_id} - {None}
    if decision == 'confirm' and student_id not in candidates:
        return jsonify({'success': False, 'message': 'That student was not one of the suggested names.'}), 400

    # Resolve the event once: only the request whose conditional UPDATE succeeds continues.
    resolved = (RecognitionEvent.query
                .filter(RecognitionEvent.id == event.id, RecognitionEvent.resolution.is_(None))
                .update({RecognitionEvent.resolution: 'confirmed' if decision == 'confirm' else 'rejected',
                         RecognitionEvent.resolved_at: utcnow()}, synchronize_session=False))
    if resolved != 1:
        db.session.rollback()
        return jsonify({'success': False, 'message': 'This match was already checked.'}), 409

    if decision == 'reject':
        audit.record('face.recognition_rejected', current_user.id, 'recognition_event', event.id,
                     session_id=session.id)
        try:
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            logger.exception("Error rejecting recognition event %s", event.id)
            return jsonify({'success': False, 'message': 'Could not save. Please try again.'}), 500
        return jsonify({'success': True, 'decision': 'reject', 'message': 'Nothing was marked.'})

    if not Enrollment.query.filter_by(course_id=course.id, student_id=student_id).first():
        db.session.rollback()
        return jsonify({'success': False, 'message': 'This student is not in this course.'}), 400
    student = db.session.get(User, student_id)
    student_info = {'id': student.id, 'name': student.display_name}

    record, already_marked, old_status = _stage_present(session.id, student_id, 'manual-confirmed')
    try:
        if not already_marked:
            _log_attendance_change(record, old_status, 'manual-confirmed', None, False)
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("Error saving a confirmed face mark in session %s", session_id)
        return jsonify({'success': False, 'message': 'Could not save the mark. Please try again.'}), 500

    body = {'success': True, 'decision': 'confirm', 'student': student_info,
            'already_marked': already_marked, 'status': record.status, 'record_id': record.id}
    body['message'] = (f'{student.display_name} is already marked {record.status}.' if already_marked
                       else f'{student.display_name} marked present.')
    return jsonify(body)


def _candidates(result):
    """[{id, name}] of an uncertain result's top two students (no scores)."""
    out = []
    for uid in (result.best_user_id, result.runner_up_user_id):
        user = db.session.get(User, uid) if uid else None
        if user is not None:
            out.append({'id': user.id, 'name': user.display_name})
    return out


def _commit_event(event, session_id):
    """Commit a staged RecognitionEvent on its own. Returns its id, or None if it could
    not be saved (logged; the teacher still gets the outcome)."""
    try:
        db.session.commit()
        return event.id
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("Could not save a recognition event for session %s", session_id)
        return None


def _stage_present(session_id, student_id, source):
    """Stage a 'present' mark from a face match (`source` system or manual-confirmed).

    Returns (record, already_marked, old_status). A face-based mark never overrides
    a teacher's mark and never rewrites a present record (D1): then nothing is
    staged and already_marked is True.
    """
    record = AttendanceRecord.query.filter_by(session_id=session_id, student_id=student_id).first()
    if record and (record.marked_by in TEACHER_MARK_SOURCES or record.status == 'present'):
        return record, True, record.status
    old_status = record.status if record else None
    if record:
        record.status = 'present'
        record.marked_by = source
        record.marked_at = datetime.now()
    else:
        record = AttendanceRecord(session_id=session_id, student_id=student_id,
                                  status='present', marked_by=source)
        db.session.add(record)
    return record, False, old_status


def _log_attendance_change(record, old_status, source, reason, is_correction):
    """Stage the AttendanceChange and AuditLog rows for a write to `record`.

    Flushes first so a newly created record has its id. Does not commit: the
    caller's commit saves the record, the change and the audit row together.
    """
    db.session.flush()
    db.session.add(AttendanceChange(
        record_id=record.id,
        old_status=old_status,
        new_status=record.status,
        source=source,
        changed_by=current_user.id,
        reason=reason,
    ))
    audit.record('attendance.correct' if is_correction else 'attendance.mark', current_user.id,
                 'attendance_record', record.id, session_id=record.session_id, student_id=record.student_id,
                 old=old_status, new=record.status, source=source, reason=reason)
    # Tell the student (same commit as the mark). No message when nothing changed.
    if old_status != record.status:
        session = db.session.get(AttendanceSession, record.session_id)
        course = db.session.get(Course, session.course_id) if session else None
        if course is not None:
            notification_service.attendance_marked(record, old_status, course, session.date, reason=reason,
                                                   source=source, is_correction=is_correction)


@bp.route('/teacher/record/<int:record_id>/history')
@login_required
@teacher_required
def record_history(record_id):
    """JSON change history of one attendance record, oldest first (course owner only)."""
    record = db.session.get(AttendanceRecord, record_id)
    if record is None:
        return jsonify({'success': False, 'message': 'This mark could not be found.'}), 404
    course = db.session.get(Course, record.session.course_id) if record.session else None
    if course is None or course.teacher_id != current_user.id:
        return jsonify({'success': False, 'message': 'You can only change classes of your own courses.'}), 403

    changes = (AttendanceChange.query.options(joinedload(AttendanceChange.changer))
               .filter_by(record_id=record.id)
               .order_by(AttendanceChange.changed_at, AttendanceChange.id).all())
    history = []
    for change in changes:
        changed_at = as_utc(change.changed_at)
        history.append({
            'changed_at': changed_at.isoformat() if changed_at else None,  # UTC; shown in local time by the page
            'by': change.changer.display_name if change.changer else None,
            'old_status': change.old_status,
            'new_status': change.new_status,
            'source': change.source,
            'reason': change.reason,
        })
    return jsonify({
        'success': True,
        'record_id': record.id,
        'student': record.student.display_name if record.student else None,
        'current_status': record.status,
        'history': history,
    })


# ---------------------------------------------------------------------------
# Reports (M4-S4): filters (course, session-date window, standing), summary,
# per-student and per-session tables, and a CSV export scoped exactly like the
# page. Every % comes from services.attendance (M2-S6 policy).
# ---------------------------------------------------------------------------

# ?status= values of the report's student filter, with their labels.
REPORT_STANDINGS = (('below', 'Below minimum attendance'), ('ok', 'At or above minimum attendance'), ('none', 'No classes yet'))


def _owned_course_or_404(course_id):
    """The course if it exists and belongs to the current teacher, else 404 (R-2)."""
    from flask import abort  # local import keeps this story's change inside the reports section
    course = db.session.get(Course, course_id)
    if course is None or course.teacher_id != current_user.id:
        abort(404)
    return course


def _report_filters(notify=True):
    """Validated report filters from the query string.

    Invalid dates are dropped with a notice; from > to drops both with an
    error, so the page falls back to the unfiltered view (R-1).
    """
    from utils.pagination import date_arg
    raw_from, date_from = date_arg('date_from')
    raw_to, date_to = date_arg('date_to')
    for raw, parsed, label in ((raw_from, date_from, 'From'), (raw_to, date_to, 'To')):
        if raw and parsed is None and notify:
            flash(f"The '{label}' date was not valid, so it was left out.", 'warning')
    if date_from and date_to and date_from > date_to:
        if notify:
            flash("The 'From' date must be before the 'To' date. Showing all dates.", 'danger')
        date_from = date_to = None
    status = request.args.get('status') or ''
    if status not in dict(REPORT_STANDINGS):
        status = ''
    return {'date_from': date_from, 'date_to': date_to, 'status': status}


def _report_data(course, filters):
    """Sessions, per-student rows (sorted, filtered) and summary for one course and filter set."""
    threshold = attendance_settings.low_attendance_threshold()
    sessions_query = AttendanceSession.query.filter(AttendanceSession.course_id == course.id)
    if filters['date_from']:
        sessions_query = sessions_query.filter(AttendanceSession.date >= filters['date_from'])
    if filters['date_to']:
        sessions_query = sessions_query.filter(AttendanceSession.date <= filters['date_to'])
    sessions = sessions_query.order_by(AttendanceSession.date, AttendanceSession.start_time,
                                       AttendanceSession.id).all()

    rows = []
    for row in attendance_service.course_student_table(course.id, filters['date_from'], filters['date_to']):
        pct = row['percentage']
        standing = 'none' if pct is None else ('below' if pct < threshold else 'ok')
        if filters['status'] and standing != filters['status']:
            continue
        stats = row['stats']
        rows.append({
            'student': row['student'],
            'enrollment': row['enrollment'],
            'present_count': stats.present,
            'absent_count': stats.absent,
            'late_count': stats.late,
            'total_sessions': stats.eligible,
            'attendance_percentage': pct,
            'standing': standing,
        })
    # Highest attendance first; students with no counted session ("—") last; then by name.
    rows.sort(key=lambda x: (x['attendance_percentage'] is None, -(x['attendance_percentage'] or 0),
                             (x['student'].display_name or '').lower()))

    attended, eligible = attendance_service.course_rates(
        [course.id], filters['date_from'], filters['date_to']).get(course.id, (0, 0))
    summary = {
        'sessions': len(sessions),
        'students': len(rows),
        'course_rate': attendance_service.percentage(attended, eligible),
        'average': attendance_service.average([r['attendance_percentage'] for r in rows]),
        'below': sum(1 for r in rows if r['standing'] == 'below'),
        'threshold': threshold,
    }
    return sessions, rows, summary


def _filter_args(filters):
    """Query-string form of the active filters (for links and the export)."""
    return {k: (v.isoformat() if isinstance(v, date) else v) for k, v in filters.items() if v}


@bp.route('/teacher/course/<int:course_id>/reports')
@login_required
@teacher_required
def course_reports(course_id):
    course = _owned_course_or_404(course_id)

    # The course picker submits ?course=<id>: switch course, keeping the other filters.
    picked = _parse_int(request.args.get('course'))
    if picked and picked != course.id:
        other = _owned_course_or_404(picked)
        return redirect(url_for('teacher.course_reports', course_id=other.id,
                                **_filter_args(_report_filters(notify=False))))

    filters = _report_filters()
    sessions, students_data, summary = _report_data(course, filters)
    session_rates = attendance_service.course_session_rates(session_ids=[s.id for s in sessions])
    return render_template('teacher/reports.html',
                           course=course,
                           courses=Course.query.filter_by(teacher_id=current_user.id).order_by(Course.code).all(),
                           filters=filters,
                           filter_args=_filter_args(filters),
                           standings=REPORT_STANDINGS,
                           students_data=students_data,
                           sessions=sessions,
                           session_rates=session_rates,
                           summary=summary,
                           course_rate=summary['course_rate'],
                           late_counts=attendance_settings.late_counts_as_present())


@bp.route('/teacher/course/<int:course_id>/export-report')
@login_required
@teacher_required
def export_attendance_report(course_id):
    """CSV of the report with the same filters, rows and order as the page (R-3)."""
    course = _owned_course_or_404(course_id)
    filters = _report_filters(notify=False)
    sessions, students_data, _ = _report_data(course, filters)

    # Every record of the listed sessions in one query: {(session_id, student_id): status}.
    session_ids = [s.id for s in sessions]
    statuses = {}
    if session_ids:
        statuses = {(sid, stid): status for sid, stid, status in
                    db.session.query(AttendanceRecord.session_id, AttendanceRecord.student_id,
                                     AttendanceRecord.status)
                    .filter(AttendanceRecord.session_id.in_(session_ids)).all()}

    output = StringIO()
    writer = csv.writer(output)
    header = ['Student ID', 'Student Name', 'Email']
    header.extend(f'Session {session.date}' for session in sessions)
    header.extend(['Present', 'Absent', 'Late', 'Attendance %'])
    writer.writerow(header)

    # Counts and % from the shared policy (M2-S6); cells are formula-safe.
    for item in students_data:
        student = item['student']
        enrolled_at = item['enrollment'].enrolled_at
        enrolled_day = enrolled_at.date() if enrolled_at else None
        row = [student.id, _csv_safe(student.display_name), _csv_safe(student.email)]
        for session in sessions:
            if enrolled_day is not None and session.date < enrolled_day:
                row.append('not counted')  # held before the student enrolled
            else:
                row.append(statuses.get((session.id, student.id), 'N/A'))
        row.extend([item['present_count'], item['absent_count'], item['late_count'],
                     attendance_service.format_pct(item['attendance_percentage'])])
        writer.writerow(row)

    # send_file needs a binary stream (Werkzeug 3.1 rejects StringIO).
    # utf-8-sig adds a BOM so Excel opens non-ASCII names correctly.
    payload = BytesIO(output.getvalue().encode('utf-8-sig'))
    suffix = ''
    if filters['date_from'] or filters['date_to']:
        suffix = f"_{filters['date_from'] or 'start'}_to_{filters['date_to'] or 'end'}"
    return send_file(
        payload,
        as_attachment=True,
        download_name=f"{_csv_filename_part(course.code)}{suffix}_attendance_report.csv",
        mimetype='text/csv'
    )


def _csv_filename_part(text):
    """A course code reduced to filename-safe characters."""
    cleaned = ''.join(ch if ch.isalnum() or ch in '-_' else '_' for ch in (text or 'course'))
    return cleaned or 'course'
