from extensions import db
from flask_login import UserMixin
from datetime import datetime, timezone
import json


def utcnow():
    """Timezone-aware UTC now, for audit timestamps (M2-S4)."""
    return datetime.now(timezone.utc)


def as_utc(value):
    """Treat a naive datetime read back from the DB (SQLite drops tzinfo) as UTC."""
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value

class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(64), unique=True, nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    role = db.Column(db.String(20), nullable=False)  # 'admin', 'teacher' or 'student'
    # The legacy face_encoding column (raw face crops) was dropped in migration 0010;
    # face data now lives only in encrypted FaceTemplate rows (face engine v2).
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    # Overrides UserMixin.is_active: Flask-Login refuses to log in an inactive
    # user, and load_user drops one that is already signed in.
    is_active = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    # Bumped on password reset; part of get_id(), so every existing session and
    # remember-me cookie for this user stops matching.
    session_version = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    # Account settings (M2-S5). full_name is optional; display_name falls back to username.
    full_name = db.Column(db.String(100), nullable=True)
    # Set by an admin password reset; while true every page redirects to /account/password.
    must_change_password = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())

    # Relationships
    courses_teaching = db.relationship('Course', backref='teacher', lazy=True, 
                                      foreign_keys='Course.teacher_id')
    enrollments = db.relationship('Enrollment', backref='student', lazy=True,
                                 foreign_keys='Enrollment.student_id')
    
    def get_id(self):
        """Session / remember-me identity: '<id>:<session_version>'."""
        return f"{self.id}:{self.session_version or 0}"

    @property
    def display_name(self):
        """Name shown to other people: the full name, else the username."""
        name = (self.full_name or '').strip()
        return name or self.username

    @property
    def face_enrolled(self):
        """True when the user has at least one face engine v2 template (M3-S2)."""
        if self.id is None:
            return False
        return db.session.query(
            FaceTemplate.query.filter(FaceTemplate.user_id == self.id).exists()).scalar()

class AcademicYear(db.Model):
    """An academic year, e.g. '2026-27'. Archived years hide all of their terms."""
    __tablename__ = 'academic_year'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50), nullable=False, unique=True)
    start_date = db.Column(db.Date, nullable=False)
    end_date = db.Column(db.Date, nullable=False)
    is_archived = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    terms = db.relationship('Term', backref='academic_year', lazy=True,
                            order_by='Term.start_date')


class Term(db.Model):
    """A term/semester inside an academic year. At most one term is current."""
    __tablename__ = 'term'

    id = db.Column(db.Integer, primary_key=True)
    academic_year_id = db.Column(db.Integer, db.ForeignKey('academic_year.id'), nullable=False)
    name = db.Column(db.String(50), nullable=False)
    start_date = db.Column(db.Date, nullable=False)
    end_date = db.Column(db.Date, nullable=False)
    is_current = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    is_archived = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (db.UniqueConstraint('academic_year_id', 'name', name='uq_term_year_name'),)

    @property
    def label(self):
        """Display name including the year, e.g. '2026-27 / Semester 1'."""
        return f"{self.academic_year.name} / {self.name}" if self.academic_year else self.name

    @property
    def is_available(self):
        """Selectable by teachers and visible to students: neither it nor its year is archived."""
        return not self.is_archived and not (self.academic_year and self.academic_year.is_archived)

    @classmethod
    def available_query(cls):
        """Terms teachers may pick: not archived and in a non-archived year."""
        return (cls.query.join(AcademicYear, cls.academic_year_id == AcademicYear.id)
                .filter(cls.is_archived.is_(False), AcademicYear.is_archived.is_(False))
                .order_by(AcademicYear.start_date.desc(), cls.start_date))

    @classmethod
    def all_ordered(cls):
        """Every term (archived included, for list filters), newest year first."""
        return (cls.query.join(AcademicYear, cls.academic_year_id == AcademicYear.id)
                .order_by(AcademicYear.start_date.desc(), cls.start_date).all())

    @classmethod
    def current(cls):
        """The current term, or None when no term is current."""
        return cls.query.filter_by(is_current=True).first()


class Classroom(db.Model):
    """A room courses can be held in. Archived rooms are hidden from teachers."""
    __tablename__ = 'classroom'

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(50), nullable=False, unique=True)
    building = db.Column(db.String(100), nullable=True)
    capacity = db.Column(db.Integer, nullable=True)
    is_archived = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    @property
    def label(self):
        return f"{self.name} ({self.building})" if self.building else self.name

    @classmethod
    def available_query(cls):
        return cls.query.filter(cls.is_archived.is_(False)).order_by(cls.name)


class Course(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    code = db.Column(db.String(20), nullable=False, unique=True)
    description = db.Column(db.Text, nullable=True)
    teacher_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    # Academic structure (M2-S3). NULL = legacy course, shown as "Unassigned term".
    term_id = db.Column(db.Integer, db.ForeignKey('term.id', name='fk_course_term_id_term'),
                        nullable=True, index=True)
    classroom_id = db.Column(db.Integer, db.ForeignKey('classroom.id', name='fk_course_classroom_id_classroom'),
                             nullable=True, index=True)

    # Relationships
    term = db.relationship('Term', backref=db.backref('courses', lazy=True))
    classroom = db.relationship('Classroom', backref=db.backref('courses', lazy=True))
    enrollments = db.relationship('Enrollment', backref='course', lazy=True,
                                cascade='all, delete-orphan')

    @staticmethod
    def filter_by_term(query, term_filter):
        """Apply a list filter: '' = all, 'none' = unassigned term, int = that term id."""
        if term_filter == 'none':
            return query.filter(Course.term_id.is_(None))
        if term_filter:
            return query.filter(Course.term_id == term_filter)
        return query
    attendance_sessions = db.relationship('AttendanceSession', backref='course', lazy=True,
                                        cascade='all, delete-orphan')
    
    def get_attendance_percentage(self, student_id):
        """Attendance % of a student in this course, or None when nothing counts yet.

        Kept for compatibility; the policy lives in services.attendance (M2-S6).
        """
        from services.attendance import student_course_stats
        return student_course_stats(student_id, self.id).percentage

class Enrollment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    student_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    course_id = db.Column(db.Integer, db.ForeignKey('course.id'), nullable=False)
    enrolled_at = db.Column(db.DateTime, default=datetime.utcnow)
    
    # Define a unique constraint to prevent duplicate enrollment
    __table_args__ = (db.UniqueConstraint('student_id', 'course_id'),)

class AttendanceSession(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    course_id = db.Column(db.Integer, db.ForeignKey('course.id'), nullable=False)
    date = db.Column(db.Date, nullable=False)
    start_time = db.Column(db.Time, nullable=False)
    end_time = db.Column(db.Time, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    
    # Relationships
    records = db.relationship('AttendanceRecord', backref='session', lazy=True,
                            cascade='all, delete-orphan')
    
    # Define a unique constraint for course_id and date to prevent duplicate sessions
    __table_args__ = (db.UniqueConstraint('course_id', 'date'),)

class AttendanceRecord(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    session_id = db.Column(db.Integer, db.ForeignKey('attendance_session.id'), nullable=False)
    student_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    status = db.Column(db.String(20), default='absent')  # 'present', 'absent', 'late'
    marked_at = db.Column(db.DateTime, default=datetime.utcnow)
    marked_by = db.Column(db.String(20), default='system')  # 'system', 'manual', 'manual-confirmed'
    
    # Define a unique constraint to prevent duplicate records
    __table_args__ = (db.UniqueConstraint('session_id', 'student_id'),)
    
    # Relationship with student
    student = db.relationship('User', foreign_keys=[student_id], backref='attendance_records')


class AttendanceChange(db.Model):
    """One write to an AttendanceRecord (M2-S4): manual mark, face mark or correction.

    Session initialisation (records created as 'absent') is not logged. Rows go
    away only with their record (session/course delete); there is no edit route.
    """
    __tablename__ = 'attendance_change'

    id = db.Column(db.Integer, primary_key=True)
    record_id = db.Column(db.Integer,
                          db.ForeignKey('attendance_record.id', name='fk_attendance_change_record_id_attendance_record',
                                        ondelete='CASCADE'),
                          nullable=False, index=True)
    old_status = db.Column(db.String(20), nullable=True)  # None when the write created the record
    new_status = db.Column(db.String(20), nullable=False)
    # 'manual', 'system' (face) or 'manual-confirmed' (teacher confirmed an uncertain face match, M3-S3)
    source = db.Column(db.String(20), nullable=False)
    # The teacher who marked it, or who operated the session for a face mark.
    changed_by = db.Column(db.Integer, db.ForeignKey('user.id', name='fk_attendance_change_changed_by_user'),
                           nullable=True)
    reason = db.Column(db.String(500), nullable=True)  # required for corrections in ended sessions
    changed_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)

    record = db.relationship('AttendanceRecord', backref=db.backref(
        'changes', lazy=True, cascade='all, delete-orphan',
        order_by=lambda: (AttendanceChange.changed_at, AttendanceChange.id)))
    changer = db.relationship('User', foreign_keys=[changed_by])


class Setting(db.Model):
    """Admin-configurable key-value setting (M2-S6). Read through services.settings,
    which applies types, defaults and validation; a missing row means the default."""
    __tablename__ = 'setting'

    key = db.Column(db.String(64), primary_key=True)
    value = db.Column(db.String(255), nullable=False)


class Notification(db.Model):
    """In-app notification for one user (M2-S6). Only its recipient can see it.

    Written by services.notifications.notify; `link` is an app-internal path.
    """
    __tablename__ = 'notification'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', name='fk_notification_user_id_user'),
                        nullable=False)
    kind = db.Column(db.String(32), nullable=False)  # e.g. 'low_attendance'
    title = db.Column(db.String(200), nullable=False)
    body = db.Column(db.Text, nullable=True)
    link = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    read_at = db.Column(db.DateTime(timezone=True), nullable=True)  # NULL = unread

    # Serves both "my notifications" and "my unread count".
    __table_args__ = (db.Index('ix_notification_user_id_read_at', 'user_id', 'read_at'),)


class FaceTemplate(db.Model):
    """One encrypted face embedding for a user (M3-S1). A user may have several.

    `ciphertext` is a Fernet token from face.crypto.encrypt_embedding (key:
    FACE_DATA_KEY); the plaintext embedding is never stored. `engine` names the
    model that produced it, since embeddings from different engines are not
    comparable. `consent_id` links the BiometricConsent the enrollment ran under
    (M3-S2; NULL only for rows written before consent records existed).
    The legacy User.face_encoding column is separate and untouched.
    """
    __tablename__ = 'face_template'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', name='fk_face_template_user_id_user'),
                        nullable=False, index=True)
    engine = db.Column(db.String(32), nullable=False)  # e.g. 'sface-2021dec'
    ciphertext = db.Column(db.LargeBinary, nullable=False)
    quality = db.Column(db.Float, nullable=False)  # detector score of the enrolled face, 0..1
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    consent_id = db.Column(db.Integer,
                           db.ForeignKey('biometric_consent.id',
                                         name='fk_face_template_consent_id_biometric_consent'),
                           nullable=True)

    user = db.relationship('User', backref=db.backref('face_templates', lazy=True,
                                                      cascade='all, delete-orphan'))
    consent = db.relationship('BiometricConsent')

    def __repr__(self):
        # Never include the ciphertext.
        return f"<FaceTemplate id={self.id} user_id={self.user_id} engine={self.engine}>"


class BiometricConsent(db.Model):
    """A student's informed consent to face enrollment (M3-S2).

    One row per consent given, recording which notice version was shown.
    Withdrawing sets `withdrawn_at` (the row is kept as the consent record);
    the face templates themselves are deleted at the same time.
    """
    __tablename__ = 'biometric_consent'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', name='fk_biometric_consent_user_id_user'),
                        nullable=False, index=True)
    notice_version = db.Column(db.String(32), nullable=False)
    given_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)
    withdrawn_at = db.Column(db.DateTime(timezone=True), nullable=True)  # NULL = still in force
    ip = db.Column(db.String(45), nullable=True)

    user = db.relationship('User', backref=db.backref('biometric_consents', lazy=True,
                                                      cascade='all, delete-orphan'))


class FaceEnrollmentDraft(db.Model):
    """Samples accepted so far in an enrollment in progress (M3-S2). At most one per user.

    `ciphertexts` is a JSON list of {"c": <Fernet token text>, "q": <detector score>}:
    encrypted embeddings only, never images. Drafts expire (see
    services.face_enrollment.DRAFT_TTL) and are deleted on completion or withdrawal.
    """
    __tablename__ = 'face_enrollment_draft'

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id', name='fk_face_enrollment_draft_user_id_user'),
                        nullable=False)
    ciphertexts = db.Column(db.Text, nullable=False, default='[]')
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (db.UniqueConstraint('user_id', name='uq_face_enrollment_draft_user_id'),)

    user = db.relationship('User', backref=db.backref('face_enrollment_drafts', lazy=True,
                                                      cascade='all, delete-orphan'))

    def __repr__(self):
        # Never include the ciphertexts.
        return f"<FaceEnrollmentDraft id={self.id} user_id={self.user_id}>"


class RecognitionEvent(db.Model):
    """One face recognition attempt in an attendance session (M3-S3).

    Scores and outcomes only: never an image, an embedding or a template.
    `outcome` is one of matched, already_marked, uncertain, no_match, quality or
    unavailable. `matched_user_id` is the best-scoring student (for matched,
    already_marked and uncertain) and `runner_up_user_id` the second best; for
    an uncertain outcome these two are the candidates the teacher may confirm.
    `resolution` ('confirmed' / 'rejected') is set once, by the teacher, on an
    uncertain event. Rows are deleted with their session.
    """
    __tablename__ = 'recognition_event'

    id = db.Column(db.Integer, primary_key=True)
    session_id = db.Column(db.Integer,
                           db.ForeignKey('attendance_session.id', name='fk_recognition_event_session_id_attendance_session',
                                         ondelete='CASCADE'),
                           nullable=False, index=True)
    teacher_id = db.Column(db.Integer, db.ForeignKey('user.id', name='fk_recognition_event_teacher_id_user'),
                           nullable=True)
    outcome = db.Column(db.String(16), nullable=False)
    quality_code = db.Column(db.String(32), nullable=True)  # for outcome 'quality', e.g. 'no_face'
    best_score = db.Column(db.Float, nullable=True)         # cosine, rounded to 3 decimals
    margin = db.Column(db.Float, nullable=True)             # best - runner-up; NULL with one candidate
    matched_user_id = db.Column(db.Integer, db.ForeignKey('user.id', name='fk_recognition_event_matched_user_id_user'),
                                nullable=True)
    runner_up_user_id = db.Column(db.Integer,
                                  db.ForeignKey('user.id', name='fk_recognition_event_runner_up_user_id_user'),
                                  nullable=True)
    candidates = db.Column(db.Integer, nullable=True)       # enrolled students compared against
    latency_ms = db.Column(db.Integer, nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow, index=True)
    resolution = db.Column(db.String(16), nullable=True)
    resolved_at = db.Column(db.DateTime(timezone=True), nullable=True)

    session = db.relationship('AttendanceSession', backref=db.backref(
        'recognition_events', lazy=True, cascade='all, delete-orphan'))


class AuditLog(db.Model):
    """Append-only audit trail (M2-S4, AD-6). Written by utils.audit.record only.

    `details` is a JSON object; it never holds passwords, tokens or face data.
    """
    __tablename__ = 'audit_log'

    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utcnow, index=True)
    actor_id = db.Column(db.Integer, db.ForeignKey('user.id', name='fk_audit_log_actor_id_user'),
                         nullable=True, index=True)
    action = db.Column(db.String(64), nullable=False, index=True)
    target_type = db.Column(db.String(32), nullable=True)
    target_id = db.Column(db.Integer, nullable=True)
    ip = db.Column(db.String(45), nullable=True)
    details = db.Column(db.Text, nullable=True)

    actor = db.relationship('User', foreign_keys=[actor_id])

    def details_dict(self):
        """`details` parsed; {} when empty or unreadable."""
        if not self.details:
            return {}
        try:
            value = json.loads(self.details)
        except (TypeError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}
