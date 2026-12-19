"""Face engine v2 (M3-S1): detection, embeddings and encrypted storage.

Public API:
    get_engine(app=None)      -> the process-wide SFaceEngine for the app's models folder
    status(app=None)          -> FaceStatus(available, message), for pages that offer face features
    init_app(app)             -> called by the app factory; logs whether face features are available
    encrypt_embedding / decrypt_embedding, FaceQualityError, ModelIntegrityError, ...

Enrollment (M3-S2, services.face_enrollment) and session recognition (M3-S3,
services.face_recognition) use it; `flask face-eval` measures FAR/FRR with it.
The legacy face_utils module was removed in migration 0010 (M3-S4 cleanup).
"""
import logging
import threading
from dataclasses import dataclass

from face.crypto import decrypt_embedding, encrypt_embedding, generate_key, load_key
from face.engine import Extraction, Face, FaceEngine, SFaceEngine, cosine_similarity
from face.errors import (FaceDataKeyMismatch, FaceError, FaceKeyError, FaceQualityError,
                         FaceUnavailableError, ModelDownloadError, ModelIntegrityError,
                         ModelMissingError)
from face.models import MODELS, resolve_models_dir, verify_model

logger = logging.getLogger(__name__)

__all__ = [
    'get_engine', 'status', 'init_app', 'FaceStatus',
    'Face', 'Extraction', 'FaceEngine', 'SFaceEngine', 'cosine_similarity',
    'encrypt_embedding', 'decrypt_embedding', 'generate_key', 'load_key',
    'FaceError', 'FaceUnavailableError', 'FaceKeyError', 'FaceDataKeyMismatch', 'FaceQualityError',
    'ModelIntegrityError', 'ModelMissingError', 'ModelDownloadError',
]

_engines = {}
_engines_lock = threading.Lock()


@dataclass(frozen=True)
class FaceStatus:
    available: bool
    message: str


def _app(app):
    if app is not None:
        return app
    from flask import current_app
    return current_app._get_current_object()


def get_engine(app=None):
    """Return the cached engine for this app's models folder, with its models loaded.

    Raises FaceKeyError when FACE_DATA_KEY is missing or invalid (face data could
    not be stored or read), and ModelMissingError / ModelIntegrityError when the
    models are absent or fail their hash check.
    """
    app = _app(app)
    load_key()  # environment key, else the admin-generated one (services.settings)
    models_dir = resolve_models_dir(app)
    with _engines_lock:
        engine = _engines.get(models_dir)
        if engine is None:
            engine = SFaceEngine(models_dir)
            _engines[models_dir] = engine
    engine.load()
    return engine


def status(app=None):
    """Whether face features can be used, with a message fit to show a user or operator.

    Checks the key and both model hashes (hashes are cached per file version).
    Never raises for the expected failure modes.
    """
    app = _app(app)
    try:
        load_key()
        models_dir = resolve_models_dir(app)
        for spec in MODELS:
            verify_model(models_dir, spec)
    except FaceUnavailableError as exc:
        return FaceStatus(False, f'Face features are unavailable: {exc}')
    return FaceStatus(True, 'Face features are available.')


def init_app(app):
    """Log at start-up whether face features are usable. Never blocks start-up.

    Only the key is checked here (cheap; environment first, then the copy saved
    in the database); model files are hash-checked when the engine is first used.
    """
    try:
        with app.app_context():
            load_key()
    except FaceKeyError as exc:
        level = logging.WARNING if app.config.get('ATTENDEASE_ENV') in ('development', 'testing') else logging.ERROR
        logger.log(level, 'Face features disabled: %s', exc)
        app.extensions['face'] = FaceStatus(False, str(exc))
        return
    app.extensions['face'] = FaceStatus(True, 'Face data key configured.')
