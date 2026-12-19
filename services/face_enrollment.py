"""Biometric consent and face enrollment (M3-S2, AD-5).

Flow for one student:
  1. give_consent()  - records a BiometricConsent for the current NOTICE_VERSION.
  2. add_sample() x3 - each image passes the quality gates (face.quality) and its
     embedding is kept, encrypted, in a short-lived FaceEnrollmentDraft.
  3. complete()      - the samples must agree with each other and must not match
     another user's templates; then 3 FaceTemplate rows replace any earlier ones.
  withdraw()         - deletes the student's v2 templates and drafts at once and
     marks their consent withdrawn.

Images are only ever held in request memory; nothing here stores, logs or
returns image bytes or embedding values. Audit rows (face.consent, face.enroll,
face.withdraw) carry ids and counts only.

Every public function commits its own transaction and raises EnrollmentError
(with an HTTP status for the route) or face.FaceQualityError for a rejected
image.
"""
import json
import logging
from dataclasses import dataclass
from datetime import timedelta
from itertools import combinations

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

import face
from extensions import db
from face.errors import FaceDataKeyMismatch, FaceUnavailableError
from models import BiometricConsent, FaceEnrollmentDraft, FaceTemplate, as_utc, utcnow
from services import face_recognition
from services import settings as face_settings
from utils import audit

logger = logging.getLogger(__name__)

# Bump whenever templates/student/face_notice.html changes in substance: students
# must then consent again before they can capture new samples.
# v2 (2026-12-19): notice rewritten in plain language; everyone is asked to agree again.
NOTICE_VERSION = '2026-12-v2'
SAMPLES_REQUIRED = 3
DRAFT_TTL = timedelta(minutes=15)

UNAVAILABLE_MESSAGE = 'Face attendance is not available right now. Your teacher will mark you by hand.'

# Short, human hints for the quality codes from face.quality.
QUALITY_HINTS = {
    'no_face': 'We can\'t see your face clearly. Face the camera in good light.',
    'multiple_faces': 'Only one face should be in view.',
    'too_small': 'Move closer to the camera.',
    'bad_image': 'The picture could not be read. Please try again.',
    'too_large': 'The picture is too large. Please try again.',
}


class EnrollmentError(Exception):
    """An enrollment step was refused. `code` is stable; `message` is fit to show the student."""

    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


@dataclass(frozen=True)
class EnrollmentStatus:
    state: str              # 'enrolled', 'not_enrolled' or 'withdrawn'
    samples: int            # stored v2 templates
    enrolled_at: object     # newest template's created_at (UTC) or None
    has_consent: bool       # consent in force for the current notice version
    draft_samples: int      # samples accepted in an unexpired draft


# ---------------------------------------------------------------- queries

def active_consent(user_id):
    """The consent in force for the current notice version, or None."""
    return (BiometricConsent.query
            .filter(BiometricConsent.user_id == user_id,
                    BiometricConsent.notice_version == NOTICE_VERSION,
                    BiometricConsent.withdrawn_at.is_(None))
            .order_by(BiometricConsent.given_at.desc(), BiometricConsent.id.desc())
            .first())


def enrolled_user_ids(user_ids):
    """The subset of `user_ids` the camera can recognise (one query; for rosters): at least
    one v2 template and consent in force for the current notice version."""
    ids = [uid for uid in user_ids if uid is not None]
    if not ids:
        return set()
    consented = (db.session.query(BiometricConsent.user_id)
                 .filter(BiometricConsent.notice_version == NOTICE_VERSION,
                         BiometricConsent.withdrawn_at.is_(None)))
    rows = (db.session.query(FaceTemplate.user_id)
            .filter(FaceTemplate.user_id.in_(ids), FaceTemplate.user_id.in_(consented)).distinct().all())
    return {row[0] for row in rows}


def _draft_expired(draft):
    created = as_utc(draft.created_at)
    return created is None or utcnow() - created > DRAFT_TTL


def _samples(draft):
    """The draft's sample list; [] for unreadable content (never raises)."""
    try:
        value = json.loads(draft.ciphertexts or '[]')
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def enrollment_status(user):
    """What the student's face registration page shows."""
    count, newest = (db.session.query(func.count(FaceTemplate.id), func.max(FaceTemplate.created_at))
                     .filter(FaceTemplate.user_id == user.id).one())
    latest = (BiometricConsent.query.filter_by(user_id=user.id)
              .order_by(BiometricConsent.given_at.desc(), BiometricConsent.id.desc()).first())
    draft = FaceEnrollmentDraft.query.filter_by(user_id=user.id).first()
    draft_samples = len(_samples(draft)) if draft is not None and not _draft_expired(draft) else 0

    if count:
        state = 'enrolled'
    elif latest is not None and latest.withdrawn_at is not None:
        state = 'withdrawn'
    else:
        state = 'not_enrolled'
    return EnrollmentStatus(state=state, samples=count, enrolled_at=as_utc(newest),
                            has_consent=active_consent(user.id) is not None,
                            draft_samples=draft_samples)


# ---------------------------------------------------------------- helpers

def _commit(what, user_id):
    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("Database error while %s for user %s", what, user_id)
        raise EnrollmentError('db_error', 'Could not save. Please try again.', 500) from None


def _require_consent(user_id):
    consent = active_consent(user_id)
    if consent is None:
        raise EnrollmentError('consent_required', 'Please agree to the notice first.', 403)
    return consent


def _engine():
    try:
        return face.get_engine()
    except FaceUnavailableError as exc:
        logger.warning("Face enrollment unavailable: %s", exc)
        raise EnrollmentError('unavailable', UNAVAILABLE_MESSAGE, 503) from None


def _invalidate_recognition_cache():
    """Drop decrypted templates cached for session recognition (M3-S3) in this process."""
    face_recognition.invalidate_all()


def purge_expired_drafts():
    """Stage deletion of every expired draft (any user). Returns the number deleted."""
    cutoff = utcnow() - DRAFT_TTL
    return (FaceEnrollmentDraft.query.filter(FaceEnrollmentDraft.created_at < cutoff)
            .delete(synchronize_session=False))


# ---------------------------------------------------------------- actions

def give_consent(user, ip=None):
    """Record consent to the current notice. Returns (consent, created)."""
    existing = active_consent(user.id)
    if existing is not None:
        return existing, False
    consent = BiometricConsent(user_id=user.id, notice_version=NOTICE_VERSION,
                               ip=(ip or '')[:45] or None)
    db.session.add(consent)
    db.session.flush()
    audit.record('face.consent', user.id, 'user', user.id,
                 consent_id=consent.id, notice_version=NOTICE_VERSION)
    _commit('recording consent', user.id)
    return consent, True


def add_sample(user, image_data):
    """Check one image and keep its encrypted embedding in the draft. Returns the sample count.

    Raises EnrollmentError (403 no consent, 503 unavailable, 409 enough samples)
    or face.FaceQualityError (the route answers 422 with a hint).
    """
    _require_consent(user.id)
    engine = _engine()
    # The image is decoded and embedded in memory only; only the encrypted embedding is kept.
    extraction = engine.extract(image_data)
    try:
        token = face.encrypt_embedding(extraction.embedding).decode('ascii')
    except FaceUnavailableError:
        raise EnrollmentError('unavailable', UNAVAILABLE_MESSAGE, 503) from None
    sample = {'c': token, 'q': float(extraction.quality)}

    for attempt in (1, 2):
        purge_expired_drafts()
        draft = FaceEnrollmentDraft.query.filter_by(user_id=user.id).first()
        if draft is None:
            draft = FaceEnrollmentDraft(user_id=user.id, ciphertexts='[]', created_at=utcnow())
            db.session.add(draft)
        samples = _samples(draft)
        if len(samples) >= SAMPLES_REQUIRED:
            db.session.rollback()
            raise EnrollmentError('enough_samples',
                                  f'You already took {SAMPLES_REQUIRED} pictures. Save them or start again.', 409)
        samples.append(sample)
        draft.ciphertexts = json.dumps(samples)
        try:
            db.session.commit()
        except IntegrityError:
            # Another request created this user's draft at the same moment; retry once on it.
            db.session.rollback()
            if attempt == 2:
                raise EnrollmentError('busy', 'Please try again.', 409) from None
            continue
        except SQLAlchemyError:
            db.session.rollback()
            logger.exception("Database error while saving a face sample for user %s", user.id)
            raise EnrollmentError('db_error', 'Could not save. Please try again.', 500) from None
        logger.info("Face sample accepted for user %s (%d/%d, quality %.3f)",
                    user.id, len(samples), SAMPLES_REQUIRED, sample['q'])
        return len(samples)


def reset_draft(user):
    """Discard the samples captured so far. Returns True if there was a draft."""
    deleted = FaceEnrollmentDraft.query.filter_by(user_id=user.id).delete(synchronize_session=False)
    _commit('discarding a face draft', user.id)
    return bool(deleted)


def _best_match_other_user(user_id, engine_name, embeddings):
    """(other_user_id, best cosine) over other users' templates, or (None, None)."""
    best_user, best_score, unreadable = None, None, 0
    rows = (db.session.query(FaceTemplate.user_id, FaceTemplate.ciphertext)
            .filter(FaceTemplate.user_id != user_id, FaceTemplate.engine == engine_name)
            .yield_per(200))
    for other_id, ciphertext in rows:
        try:
            stored = face.decrypt_embedding(ciphertext)
        except FaceDataKeyMismatch:
            unreadable += 1
            continue
        score = max(face.cosine_similarity(stored, emb) for emb in embeddings)
        if best_score is None or score > best_score:
            best_user, best_score = other_id, score
    if unreadable:
        logger.warning("Duplicate check skipped %d unreadable face template(s) (key mismatch)", unreadable)
    return best_user, best_score


def complete(user):
    """Turn a full, consistent draft into SAMPLES_REQUIRED templates. Returns the number stored.

    Raises EnrollmentError: 403 no consent, 503 unavailable, 409 not enough samples
    or duplicate, 422 inconsistent samples (the draft is reset).
    """
    consent = _require_consent(user.id)
    engine = _engine()
    draft = FaceEnrollmentDraft.query.filter_by(user_id=user.id).first()
    if draft is None or _draft_expired(draft):
        if draft is not None:
            db.session.delete(draft)
            _commit('discarding an expired face draft', user.id)
        raise EnrollmentError('not_enough_samples',
                              'Your pictures timed out. Please take them again.', 409)
    samples = _samples(draft)
    if len(samples) != SAMPLES_REQUIRED:
        raise EnrollmentError('not_enough_samples',
                              f'Take {SAMPLES_REQUIRED} pictures before saving.', 409)

    # Claim the draft: only the request whose DELETE removes it continues, so two
    # concurrent "finish" requests cannot both store templates.
    claimed = (FaceEnrollmentDraft.query.filter_by(id=draft.id)
               .delete(synchronize_session=False))
    if claimed != 1:
        db.session.rollback()
        raise EnrollmentError('busy', 'Already saving. Please wait.', 409)

    try:
        embeddings = [face.decrypt_embedding(s['c'].encode('ascii')) for s in samples]
        qualities = [float(s.get('q', 0.0)) for s in samples]
    except (FaceDataKeyMismatch, KeyError, TypeError, AttributeError, ValueError):
        _commit('discarding an unreadable face draft', user.id)
        raise EnrollmentError('restart', 'Something went wrong with your pictures. Please take them again.', 422) \
            from None

    # 1. The samples must agree with each other.
    min_cfg = face_settings.face_sample_consistency()
    pairwise = [face.cosine_similarity(a, b) for a, b in combinations(embeddings, 2)]
    if min(pairwise) < min_cfg:
        _commit('discarding an inconsistent face draft', user.id)
        logger.info("Face enrollment for user %s rejected: samples inconsistent (min %.3f)",
                    user.id, min(pairwise))
        raise EnrollmentError('inconsistent', "The pictures don't look like the same face. Please take them again.", 422)

    # 2. The face must not already belong to another account.
    threshold = face_settings.face_match_threshold()
    other_id, best = _best_match_other_user(user.id, engine.name, embeddings)
    if best is not None and best >= threshold:
        audit.record('face.enroll', user.id, 'user', user.id,
                     outcome='blocked_duplicate', other_user_id=other_id)
        _commit('recording a blocked duplicate enrollment', user.id)
        logger.info("Face enrollment for user %s blocked: possible duplicate of user %s", user.id, other_id)
        raise EnrollmentError('duplicate', 'This face may already be set up on another account. '
                                           'Please talk to your teacher.', 409)

    # 3. Store the new templates, replacing any earlier v2 enrollment of this user.
    replaced = (FaceTemplate.query.filter_by(user_id=user.id)
                .delete(synchronize_session=False))
    for emb, quality in zip(embeddings, qualities):
        db.session.add(FaceTemplate(user_id=user.id, engine=engine.name,
                                    ciphertext=face.encrypt_embedding(emb),
                                    quality=round(quality, 3), consent_id=consent.id))
    audit.record('face.enroll', user.id, 'user', user.id, outcome='enrolled',
                 samples=len(embeddings), replaced=replaced, consent_id=consent.id, engine=engine.name)
    _commit('storing face templates', user.id)
    _invalidate_recognition_cache()
    db.session.expire(user)
    logger.info("Face enrollment stored for user %s (%d templates, replaced %d)",
                user.id, len(embeddings), replaced)
    return len(embeddings)


def withdraw(user):
    """Delete the student's v2 templates and drafts and mark their consent withdrawn.

    Works whether or not face features are available (no key or models needed).
    Returns a dict of counts; nothing is audited when there was nothing to withdraw.
    """
    templates = (FaceTemplate.query.filter_by(user_id=user.id)
                 .delete(synchronize_session=False))
    drafts = (FaceEnrollmentDraft.query.filter_by(user_id=user.id)
              .delete(synchronize_session=False))
    consents = (BiometricConsent.query
                .filter(BiometricConsent.user_id == user.id, BiometricConsent.withdrawn_at.is_(None))
                .update({BiometricConsent.withdrawn_at: utcnow()}, synchronize_session=False))
    counts = {'templates_deleted': templates, 'drafts_deleted': drafts, 'consents_withdrawn': consents}
    if any(counts.values()):
        audit.record('face.withdraw', user.id, 'user', user.id, **counts)
    _commit('withdrawing face consent', user.id)
    _invalidate_recognition_cache()
    db.session.expire(user)
    return counts
