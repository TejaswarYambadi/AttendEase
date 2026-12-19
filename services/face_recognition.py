"""Face recognition in attendance sessions (M3-S3, AD-5).

One webcam frame -> one outcome:

    matched      best >= FACE_MATCH_THRESHOLD and best - runner-up >= FACE_MATCH_MARGIN
    uncertain    best >= threshold but the runner-up is within the margin: nothing is
                 marked; the teacher confirms one candidate or rejects
    no_match     best < threshold, or no student of the course has v2 templates
    quality      no face, several faces, face too small, unreadable image
    unavailable  no FACE_DATA_KEY or no verified models

A student's score is the maximum cosine similarity between the frame and each of
their v2 templates (services.face_enrollment stores 3). Only students enrolled in
the session's course who have templates of the current engine are compared; a
student without v2 templates is never matched. The legacy User.face_encoding
data is not read here.

Templates are decrypted once per session and kept in this process for
GALLERY_TTL. Each request re-checks a cheap fingerprint of the course's
templates (user id, count, newest id), so a withdrawal, re-enrollment or course
change is picked up on the next frame even in another worker process.
`invalidate_session` / `invalidate_all` drop entries explicitly (session end,
enrollment changes).

Threshold and margin are configuration defaults, not measured operating points:
measure them on the institution's own data with `flask face-eval`. There is no
liveness detection. Images and embeddings are never logged or stored; the
RecognitionEvent row holds scores and ids only.
"""
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import timedelta

import numpy as np
from sqlalchemy import func

import face
from extensions import db
from face.errors import FaceDataKeyMismatch, FaceQualityError, FaceUnavailableError
from models import BiometricConsent, Enrollment, FaceTemplate, RecognitionEvent
from services import settings as face_settings

logger = logging.getLogger(__name__)

GALLERY_TTL = timedelta(minutes=10)
# At most this many sessions' decrypted templates are kept per process (oldest dropped first).
GALLERY_MAX_SESSIONS = 32
# How long the teacher has to confirm or reject an uncertain outcome.
CONFIRM_WINDOW = timedelta(minutes=10)

DEFAULT_THRESHOLD = 0.363
DEFAULT_MARGIN = 0.05

UNAVAILABLE_MESSAGE = 'The camera can\'t recognise faces right now. Mark students by hand.'

# Short hints for the teacher, by face.quality code.
QUALITY_HINTS = {
    'no_face': 'No clear face in view. Ask the student to face the camera in good light.',
    'multiple_faces': 'More than one face in view. Only one student at a time.',
    'too_small': 'The face is too small. Ask the student to come closer.',
    'bad_image': 'The camera picture didn\'t work. Try again.',
    'too_large': 'The camera picture is too large. Try again.',
}

OUTCOMES = ('matched', 'already_marked', 'uncertain', 'no_match', 'quality', 'unavailable')


@dataclass
class Recognition:
    """The result of matching one frame. Holds scores and ids only, never the embedding."""
    outcome: str                       # see OUTCOMES (already_marked is decided by the route)
    best_user_id: int = None
    best_score: float = None
    runner_up_user_id: int = None
    runner_up_score: float = None
    candidates: int = 0                # students compared
    quality_code: str = None
    message: str = ''
    latency_ms: int = None

    @property
    def margin(self):
        if self.best_score is None or self.runner_up_score is None:
            return None
        return self.best_score - self.runner_up_score


@dataclass
class _Gallery:
    fingerprint: frozenset
    expires: float                     # time.monotonic() deadline
    users: dict = field(repr=False)    # user_id -> np.ndarray (n_templates, 128), unit rows


_galleries = {}
_galleries_lock = threading.Lock()


# ---------------------------------------------------------------- settings

def threshold():
    """FACE_MATCH_THRESHOLD: environment -> Admin > Face evaluation setting -> default (M3-S5)."""
    return face_settings.face_match_threshold()


def margin_required():
    """FACE_MATCH_MARGIN: environment -> Admin > Face evaluation setting -> default (M3-S5)."""
    return face_settings.face_match_margin()


def classify(best, runner_up, match_threshold, margin):
    """'matched', 'uncertain' or 'no_match' for a best score and the runner-up's (None if absent).

    With a single candidate there is no runner-up, so only the threshold applies.
    """
    if best is None or best < match_threshold:
        return 'no_match'
    if runner_up is not None and best - runner_up < margin:
        return 'uncertain'
    return 'matched'


# ---------------------------------------------------------------- gallery cache

def invalidate_session(session_id):
    """Drop one session's decrypted templates from this process."""
    with _galleries_lock:
        _galleries.pop(session_id, None)


def invalidate_all():
    """Drop every cached gallery in this process (after any enrollment or withdrawal)."""
    with _galleries_lock:
        _galleries.clear()


def _fingerprint(course_id, engine_name):
    """(user_id, template count, newest template id) for each enrolled student with templates.

    Only students whose consent is in force for the current notice version are
    included: after the notice changes, a student is not matched (their stored
    data is kept, not used) until they agree again.
    """
    from services.face_enrollment import NOTICE_VERSION  # local: face_enrollment imports this module
    consented = (db.session.query(BiometricConsent.user_id)
                 .filter(BiometricConsent.notice_version == NOTICE_VERSION,
                         BiometricConsent.withdrawn_at.is_(None)))
    rows = (db.session.query(FaceTemplate.user_id, func.count(FaceTemplate.id), func.max(FaceTemplate.id))
            .join(Enrollment, Enrollment.student_id == FaceTemplate.user_id)
            .filter(Enrollment.course_id == course_id, FaceTemplate.engine == engine_name,
                    FaceTemplate.user_id.in_(consented))
            .group_by(FaceTemplate.user_id).all())
    return frozenset((int(uid), int(n), int(newest)) for uid, n, newest in rows)


def _load_gallery(user_ids, engine_name):
    """Decrypt the templates of `user_ids`. Unreadable ones (key mismatch) are skipped and counted."""
    users, unreadable = {}, 0
    if not user_ids:
        return users
    rows = (db.session.query(FaceTemplate.user_id, FaceTemplate.ciphertext)
            .filter(FaceTemplate.user_id.in_(list(user_ids)), FaceTemplate.engine == engine_name)
            .order_by(FaceTemplate.user_id, FaceTemplate.id).all())
    vectors = {}
    for uid, ciphertext in rows:
        try:
            vec = face.decrypt_embedding(ciphertext)
        except FaceDataKeyMismatch:
            unreadable += 1
            continue
        norm = float(np.linalg.norm(vec))
        if norm == 0.0 or not np.isfinite(norm):
            unreadable += 1
            continue
        vectors.setdefault(uid, []).append(vec / norm)
    for uid, vecs in vectors.items():
        users[uid] = np.vstack(vecs).astype(np.float32)
    if unreadable:
        logger.warning("Recognition skipped %d unreadable face template(s) (key mismatch)", unreadable)
    return users


def _gallery(session_id, course_id, engine_name):
    """The decrypted templates of the session's enrolled students, cached for GALLERY_TTL."""
    fingerprint = _fingerprint(course_id, engine_name)
    now = time.monotonic()
    with _galleries_lock:
        cached = _galleries.get(session_id)
        if cached is not None and cached.expires > now and cached.fingerprint == fingerprint:
            return cached.users
    users = _load_gallery({uid for uid, _, _ in fingerprint}, engine_name)
    entry = _Gallery(fingerprint=fingerprint, expires=now + GALLERY_TTL.total_seconds(), users=users)
    with _galleries_lock:
        _galleries[session_id] = entry
        # Bound memory: drop expired entries, then the oldest beyond the cap.
        for sid in [sid for sid, g in _galleries.items() if g.expires <= now]:
            _galleries.pop(sid, None)
        while len(_galleries) > GALLERY_MAX_SESSIONS:
            oldest = min(_galleries, key=lambda sid: _galleries[sid].expires)
            _galleries.pop(oldest, None)
    return users


# ---------------------------------------------------------------- matching

def rank(probe, users):
    """[(user_id, score)] best first; a student's score is the max over their templates."""
    probe = np.asarray(probe, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(probe))
    if norm == 0.0 or not np.isfinite(norm):
        return []
    probe = probe / norm
    scored = [(uid, float(np.max(mat @ probe))) for uid, mat in users.items()]
    scored.sort(key=lambda item: (-item[1], item[0]))
    return scored


def recognize(session_id, course_id, image_data):
    """Match one frame against the session's enrolled students. Never marks anything.

    Returns a Recognition. Quality failures and an unavailable engine are outcomes,
    not exceptions.
    """
    started = time.monotonic()

    def done(result):
        result.latency_ms = int(round((time.monotonic() - started) * 1000))
        return result

    try:
        engine = face.get_engine()
    except FaceUnavailableError as exc:
        # The operator reason (missing key / models) is logged, never shown to the teacher.
        logger.warning("Face recognition unavailable: %s", exc)
        return done(Recognition('unavailable', message=UNAVAILABLE_MESSAGE))

    try:
        extraction = engine.extract(image_data)
    except FaceQualityError as exc:
        return done(Recognition('quality', quality_code=exc.code,
                                message=QUALITY_HINTS.get(exc.code, exc.message)))
    except FaceUnavailableError as exc:
        logger.warning("Face recognition unavailable: %s", exc)
        return done(Recognition('unavailable', message=UNAVAILABLE_MESSAGE))

    try:
        users = _gallery(session_id, course_id, engine.name)
    except FaceUnavailableError as exc:  # e.g. the key became invalid
        logger.warning("Face recognition unavailable: %s", exc)
        return done(Recognition('unavailable', message=UNAVAILABLE_MESSAGE))
    if not users:
        return done(Recognition('no_match', candidates=0,
                                message='No student in this course has set up face attendance yet. Mark attendance by hand.'))

    ranked = rank(extraction.embedding, users)
    if not ranked:
        return done(Recognition('no_match', candidates=len(users),
                                message='Couldn\'t tell who this is. Mark attendance by hand.'))
    best_uid, best = ranked[0]
    runner_uid, runner = ranked[1] if len(ranked) > 1 else (None, None)
    outcome = classify(best, runner, threshold(), margin_required())
    result = Recognition(outcome, best_user_id=best_uid, best_score=best,
                         runner_up_user_id=runner_uid, runner_up_score=runner, candidates=len(users))
    if outcome == 'no_match':
        result.message = 'Couldn\'t tell who this is. Mark attendance by hand.'
    elif outcome == 'uncertain':
        result.message = 'Not sure who this is. Pick the right student or mark attendance by hand.'
    done(result)
    logger.info("Face recognition session=%s outcome=%s best=%.3f margin=%s candidates=%d %d ms",
                session_id, outcome, best,
                'n/a' if result.margin is None else f'{result.margin:.3f}', len(users), result.latency_ms)
    return result


# ---------------------------------------------------------------- event log

def _round(value):
    return None if value is None else round(float(value), 3)


def record_event(session_id, teacher_id, result, outcome=None):
    """Stage a RecognitionEvent for `result` (no commit). `outcome` overrides result.outcome.

    For no_match and quality outcomes the student ids are not kept: only the score.
    """
    outcome = outcome or result.outcome
    keep_ids = outcome in ('matched', 'already_marked', 'uncertain')
    event = RecognitionEvent(
        session_id=session_id,
        teacher_id=teacher_id,
        outcome=outcome,
        quality_code=result.quality_code,
        best_score=_round(result.best_score),
        margin=_round(result.margin),
        matched_user_id=result.best_user_id if keep_ids else None,
        runner_up_user_id=result.runner_up_user_id if keep_ids else None,
        candidates=result.candidates,
        latency_ms=result.latency_ms,
    )
    db.session.add(event)
    return event
