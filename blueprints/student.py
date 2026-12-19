"""Student pages: dashboard, enrollment, face registration and attendance history."""
import logging

from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload

import face
from extensions import db
from face.errors import FaceQualityError
from models import AttendanceRecord, AttendanceSession, Course, Enrollment, Term
from services import attendance as attendance_service
from services import dashboards
from services import face_enrollment
from services import notifications as notification_service
from utils.decorators import student_required
from utils.http import _invalid_body, _json_body, _parse_int, _wants_json
from utils.pagination import date_arg, paginate

logger = logging.getLogger(__name__)

bp = Blueprint('student', __name__)


@bp.route('/student/dashboard')
@login_required
@student_required
def student_dashboard():
    # View-model (M4-S2): only this student's courses and records, bounded queries.
    return render_template('student/dashboard.html', **dashboards.student_view(current_user))


def _offered_courses_query(current_term):
    """Courses open for enrollment (M2-S3).

    With a current term: that term's courses plus legacy courses with no term.
    With none: courses with no term plus courses in any non-archived term of a
    non-archived year. Courses in archived terms are never offered.
    """
    if current_term is not None and current_term.is_available:
        return Course.query.filter(or_(Course.term_id == current_term.id, Course.term_id.is_(None)))
    available_ids = Term.available_query().with_entities(Term.id)
    return Course.query.filter(or_(Course.term_id.is_(None), Course.term_id.in_(available_ids)))


@bp.route('/student/enroll', methods=['GET', 'POST'])
@login_required
@student_required
def enroll_courses():
    current_term = Term.current()
    if request.method == 'POST':
        raw_course_id = request.form.get('course_id')
        course_id = _parse_int(raw_course_id)

        if not raw_course_id:
            flash('Please choose a course.', 'danger')
        elif course_id is None or db.session.get(Course, course_id) is None:
            # Never create an enrollment for a course that does not exist.
            flash('We couldn\'t find that course.', 'danger')
        elif _offered_courses_query(current_term).filter(Course.id == course_id).first() is None:
            # The page only lists offered courses; refuse a crafted POST for any other.
            flash('You can\'t join this course this term.', 'danger')
        else:
            # Check if already enrolled
            existing_enrollment = Enrollment.query.filter_by(
                course_id=course_id,
                student_id=current_user.id
            ).first()
            
            if existing_enrollment:
                flash('You have already joined this course.', 'warning')
            else:
                # Create new enrollment
                new_enrollment = Enrollment(
                    course_id=course_id,
                    student_id=current_user.id
                )
                
                try:
                    db.session.add(new_enrollment)
                    # Student and teacher are told in the same commit.
                    notification_service.student_joined(current_user, db.session.get(Course, course_id))
                    db.session.commit()
                except IntegrityError:
                    # A concurrent request enrolled the same student first.
                    db.session.rollback()
                    flash('You have already joined this course.', 'warning')
                else:
                    flash('You joined the course.', 'success')
                    return redirect(url_for('student.student_dashboard'))
    
    # Get courses I'm enrolled in
    enrolled_course_ids = [e.course_id for e in Enrollment.query.filter_by(student_id=current_user.id).all()]
    
    # Courses offered this term that the student has not enrolled in yet
    offered = _offered_courses_query(current_term).options(
        joinedload(Course.term).joinedload(Term.academic_year), joinedload(Course.classroom))
    available_courses = offered.filter(~Course.id.in_(enrolled_course_ids) if enrolled_course_ids else True).all()

    return render_template('student/enrollment.html', available_courses=available_courses,
                           current_term=current_term)

# ---------------------------------------------------------------- face registration (M3-S2)
# Consent -> 3 checked samples -> encrypted templates, on face engine v2. Images
# stay in request memory; see services.face_enrollment.

def _face_json_error(code, message, status):
    return jsonify({'success': False, 'accepted': False, 'code': code, 'message': message}), status


@bp.route('/student/face-registration')
@login_required
@student_required
def face_registration():
    face_status = face.status()
    if not face_status.available:
        # The operator-facing reason (missing key or models) is logged, never shown to students.
        logger.info("Face registration page shown as unavailable: %s", face_status.message)
    status = face_enrollment.enrollment_status(current_user)
    return render_template('student/face_registration.html',
                           available=face_status.available,
                           status=status,
                           # The capture UI exists only with consent and a working engine.
                           show_capture=face_status.available and status.has_consent,
                           notice_version=face_enrollment.NOTICE_VERSION,
                           samples_required=face_enrollment.SAMPLES_REQUIRED,
                           draft_ttl_minutes=int(face_enrollment.DRAFT_TTL.total_seconds() // 60),
                           unavailable_message=face_enrollment.UNAVAILABLE_MESSAGE)


@bp.route('/student/face-registration/consent', methods=['POST'])
@login_required
@student_required
def face_consent():
    if not face.status().available:
        flash(face_enrollment.UNAVAILABLE_MESSAGE, 'warning')
        return redirect(url_for('student.face_registration'))
    if request.form.get('agree') != 'yes':
        flash('Please tick the box to say you have read this and agree.', 'danger')
        return redirect(url_for('student.face_registration'))
    try:
        _, created = face_enrollment.give_consent(current_user, request.remote_addr)
    except face_enrollment.EnrollmentError as exc:
        flash(exc.message, 'danger')
    else:
        if not created:
            flash('You have already agreed.', 'info')
        elif face_enrollment.enrollment_status(current_user).state == 'enrolled':
            # Agreed again after a notice update: their saved pictures work again.
            flash('Thank you. Face attendance is on again. You don\'t need to take new pictures.', 'success')
        else:
            flash('Thank you. Now take your face pictures.', 'success')
    return redirect(url_for('student.face_registration'))


@bp.route('/student/face-registration/capture', methods=['POST'])
@login_required
@student_required
def face_capture():
    if not face.status().available:
        return _face_json_error('unavailable', face_enrollment.UNAVAILABLE_MESSAGE, 503)
    if face_enrollment.active_consent(current_user.id) is None:
        return _face_json_error('consent_required', 'Please agree to the notice first.', 403)
    data = _json_body()
    if data is None:
        return _invalid_body()
    image_data = data.get('image')
    if not image_data or not isinstance(image_data, str):
        return _face_json_error('bad_image', 'No picture was received. Please try again.', 400)
    try:
        count = face_enrollment.add_sample(current_user, image_data)
    except FaceQualityError as exc:
        return _face_json_error(exc.code, face_enrollment.QUALITY_HINTS.get(exc.code, exc.message), 422)
    except face_enrollment.EnrollmentError as exc:
        return _face_json_error(exc.code, exc.message, exc.status)
    return jsonify({'success': True, 'accepted': True, 'samples': count,
                    'required': face_enrollment.SAMPLES_REQUIRED})


@bp.route('/student/face-registration/reset', methods=['POST'])
@login_required
@student_required
def face_reset():
    """Discard the samples captured so far (the "start again" button)."""
    try:
        face_enrollment.reset_draft(current_user)
    except face_enrollment.EnrollmentError as exc:
        if _wants_json():
            return _face_json_error(exc.code, exc.message, exc.status)
        flash(exc.message, 'danger')
        return redirect(url_for('student.face_registration'))
    if _wants_json():
        return jsonify({'success': True, 'samples': 0})
    return redirect(url_for('student.face_registration'))


@bp.route('/student/face-registration/complete', methods=['POST'])
@login_required
@student_required
def face_complete():
    if not face.status().available:
        if _wants_json():
            return _face_json_error('unavailable', face_enrollment.UNAVAILABLE_MESSAGE, 503)
        flash(face_enrollment.UNAVAILABLE_MESSAGE, 'warning')
        return redirect(url_for('student.face_registration'))
    try:
        stored = face_enrollment.complete(current_user)
    except face_enrollment.EnrollmentError as exc:
        if _wants_json():
            return _face_json_error(exc.code, exc.message, exc.status)
        flash(exc.message, 'danger')
        return redirect(url_for('student.face_registration'))
    notification_service.save_now(notification_service.face_ready, current_user)
    flash(f'Face attendance is set up ({stored} pictures used).', 'success')
    target = url_for('student.face_registration')
    if _wants_json():
        return jsonify({'success': True, 'samples': stored, 'redirect': target})
    return redirect(target)


def _withdraw_face_data():
    """Shared by face_withdraw and the legacy update_face URL. Needs confirm=yes."""
    if request.form.get('confirm') != 'yes':
        flash('Please tick the box to confirm you want to turn off face attendance and delete your face data.', 'warning')
        return redirect(url_for('student.face_registration'))
    try:
        counts = face_enrollment.withdraw(current_user)
    except face_enrollment.EnrollmentError as exc:
        flash(exc.message, 'danger')
        return redirect(url_for('student.face_registration'))
    if any(counts.values()):
        notification_service.save_now(notification_service.face_removed, current_user)
        flash('You turned off face attendance and your face data was deleted. '
              'Your teacher will mark you by hand.', 'info')
    else:
        flash('Face attendance was not set up, so there was nothing to delete.', 'info')
    return redirect(url_for('student.face_registration'))


@bp.route('/student/face-registration/withdraw', methods=['POST'])
@login_required
@student_required
def face_withdraw():
    return _withdraw_face_data()


@bp.route('/student/update-face', methods=['POST'])
@login_required
@student_required
def update_face():
    """Legacy URL of the old "Update Face" button: now an alias of face_withdraw (M3-S2)."""
    return _withdraw_face_data()

HISTORY_PER_PAGE = 25  # rows per page of the attendance history (M4-S4)


def _history_filters(course_ids):
    """Validated history filters: course (one of the student's courses, else 404), dates.

    from > to drops both dates with an error so the unfiltered history shows.
    """
    raw_course = (request.args.get('course') or '').strip()
    course_id = _parse_int(raw_course) if raw_course else None
    if raw_course and course_id is None:
        flash('That course choice didn\'t work, so we showed all courses.', 'warning')
    elif course_id is not None and course_id not in course_ids:
        abort(404)  # not one of this student's courses
    raw_from, date_from = date_arg('date_from')
    raw_to, date_to = date_arg('date_to')
    for raw, parsed, label in ((raw_from, date_from, 'From'), (raw_to, date_to, 'To')):
        if raw and parsed is None:
            flash(f"The '{label}' date wasn't a real date, so we ignored it.", 'warning')
    if date_from and date_to and date_from > date_to:
        flash("The 'From' date must come before the 'To' date. Showing all dates.", 'danger')
        date_from = date_to = None
    return {'course': course_id, 'date_from': date_from, 'date_to': date_to}


@bp.route('/student/attendance')
@login_required
@student_required
def student_attendance():
    # Enrolled courses (inner join skips orphan enrollments whose course is gone).
    enrolled = (db.session.query(Enrollment, Course)
                .join(Course, Course.id == Enrollment.course_id)
                .filter(Enrollment.student_id == current_user.id)
                .order_by(Course.code).all())
    stats = attendance_service.student_stats(current_user.id)
    attendance_data = []
    for enrollment, course in enrolled:
        course_stats = stats.get(course.id)
        attendance_data.append({
            'course': course,
            'enrollment': enrollment,
            'counted': course_stats.eligible if course_stats else 0,
            'attendance_percentage': course_stats.percentage if course_stats else None,
        })

    filters = _history_filters({course.id for _, course in enrolled})

    # History rows: only sessions on or after the enrollment day count (M2-S6), so only those
    # are listed. One paginated query; a session with no record shows as N/A.
    history = (db.session.query(AttendanceSession, Course, AttendanceRecord.status)
               .join(Enrollment, and_(Enrollment.course_id == AttendanceSession.course_id,
                                      Enrollment.student_id == current_user.id,
                                      attendance_service._session_on_or_after_enrollment()))
               .join(Course, Course.id == AttendanceSession.course_id)
               .outerjoin(AttendanceRecord, and_(AttendanceRecord.session_id == AttendanceSession.id,
                                                 AttendanceRecord.student_id == current_user.id)))
    if filters['course']:
        history = history.filter(AttendanceSession.course_id == filters['course'])
    if filters['date_from']:
        history = history.filter(AttendanceSession.date >= filters['date_from'])
    if filters['date_to']:
        history = history.filter(AttendanceSession.date <= filters['date_to'])
    pagination = paginate(history.order_by(AttendanceSession.date.desc(), AttendanceSession.start_time.desc(),
                                           AttendanceSession.id.desc()), HISTORY_PER_PAGE)
    rows = [{'date': session.date, 'course': course, 'status': status or 'N/A'}
            for session, course, status in pagination.items]

    filter_args = {'course': filters['course'],
                   'date_from': filters['date_from'].isoformat() if filters['date_from'] else None,
                   'date_to': filters['date_to'].isoformat() if filters['date_to'] else None}
    return render_template('student/attendance.html', attendance_data=attendance_data, rows=rows,
                           pagination=pagination, filters=filters,
                           filter_args={k: v for k, v in filter_args.items() if v})
