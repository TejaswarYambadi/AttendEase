"""Environment-specific configuration.

Values are read from the environment when a config object is *instantiated*
(not at import time), so tests and CLI runs see the current environment.

Select a config with ATTENDEASE_ENV (development | testing | production).
The default is production: a forgotten setting means debug off and a
required secret key, never an exposed debugger.
"""
import os
from datetime import timedelta

DEFAULT_ENV = 'production'
_TRUTHY = {'1', 'true', 'yes', 'on'}


def _env_flag(name):
    return os.environ.get(name, '').strip().lower() in _TRUTHY


def _env_cosine(name, default):
    """A cosine-similarity setting from the environment, in (0, 1]. Raises ValueError if invalid."""
    raw = (os.environ.get(name) or '').strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{name} must be a number between 0 and 1.") from None
    if not 0.0 < value <= 1.0:
        raise ValueError(f"{name} must be a number between 0 and 1.")
    return value


def _env_margin(name, default):
    """A cosine-similarity margin from the environment, in [0, 1). Raises ValueError if invalid."""
    raw = (os.environ.get(name) or '').strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{name} must be a number from 0 up to (not including) 1.") from None
    if not 0.0 <= value < 1.0:
        raise ValueError(f"{name} must be a number from 0 up to (not including) 1.")
    return value


class BaseConfig:
    """Settings shared by every environment."""

    ENV_NAME = None
    DEBUG = False
    TESTING = False
    # True when FLASK_SECRET_KEY is mandatory (the app refuses to start without it).
    REQUIRE_SECRET_KEY = True
    SQLALCHEMY_TRACK_MODIFICATIONS = False

    # Hard cap on request bodies (webcam frames are base64 JPEGs, well under
    # this). Larger requests get a 413 before any view code runs.
    MAX_CONTENT_LENGTH = 4 * 1024 * 1024

    # Cookie hardening (session + Flask-Login remember-me). SECURE cookies are
    # only sent over HTTPS, so production must be served behind TLS; development
    # and testing override SECURE to False so http://localhost keeps working.
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = 'Lax'
    SESSION_COOKIE_SECURE = True
    REMEMBER_COOKIE_HTTPONLY = True
    REMEMBER_COOKIE_SAMESITE = 'Lax'
    REMEMBER_COOKIE_SECURE = True
    REMEMBER_COOKIE_DURATION = timedelta(days=14)

    # CSRF (Flask-WTF). Tokens are bound to the session; enabled in every env.
    WTF_CSRF_ENABLED = True

    # Login throttling (see security.LoginThrottle): after MAX_FAILURES failed
    # logins for one (IP, username) within WINDOW seconds, refuse further
    # attempts for LOCKOUT seconds.
    LOGIN_THROTTLE_MAX_FAILURES = 5
    LOGIN_THROTTLE_WINDOW_SECONDS = 15 * 60
    LOGIN_THROTTLE_LOCKOUT_SECONDS = 15 * 60

    def __init__(self):
        # A relative SQLite path is resolved under instance/ by Flask-SQLAlchemy,
        # so the default keeps using instance/attendance.db as before.
        self.SQLALCHEMY_DATABASE_URI = os.environ.get('DATABASE_URL') or 'sqlite:///attendance.db'
        self.SECRET_KEY = os.environ.get('FLASK_SECRET_KEY') or None
        self.LOG_LEVEL = (os.environ.get('LOG_LEVEL') or 'INFO').upper()
        # Face engine v2 (M3-S1). FACE_DATA_KEY is a Fernet key that encrypts stored face
        # embeddings; without it face features are disabled (it is never generated
        # automatically). FACE_MODELS_DIR defaults to <instance>/models (see face.models).
        self.FACE_DATA_KEY = os.environ.get('FACE_DATA_KEY') or None
        self.FACE_MODELS_DIR = os.environ.get('FACE_MODELS_DIR') or None
        # Cosine similarity at or above which two faces are treated as the same person.
        # 0.363 is the SFace reference value from OpenCV Zoo: a starting point, not a
        # measured operating point (M3-S3 adds the evaluation). Used by the enrollment
        # duplicate check (M3-S2) and by recognition (M3-S3).
        self.FACE_MATCH_THRESHOLD = _env_cosine('FACE_MATCH_THRESHOLD', 0.363)
        # Recognition (M3-S3) accepts the best match only if it beats the runner-up
        # student by at least this much; otherwise the teacher confirms. A default,
        # not a measured value: evaluate with `flask face-eval` on your own data.
        self.FACE_MATCH_MARGIN = _env_margin('FACE_MATCH_MARGIN', 0.05)
        # Minimum pairwise cosine between the enrollment samples of one student (M3-S2).
        self.FACE_SAMPLE_CONSISTENCY = _env_cosine('FACE_SAMPLE_CONSISTENCY', 0.6)
        # Face settings set in the environment win over the admin's saved values (M3-S5,
        # services.settings): environment -> `setting` table -> the defaults above.
        self.FACE_SETTINGS_FROM_ENV = frozenset(
            name for name in ('FACE_DATA_KEY', 'FACE_MATCH_THRESHOLD', 'FACE_MATCH_MARGIN',
                              'FACE_SAMPLE_CONSISTENCY')
            if (os.environ.get(name) or '').strip())
        # Apply pending migrations at start-up (SQLite only, backup first; M3-S5).
        # ATTENDEASE_AUTO_MIGRATE=0 turns it off.
        self.AUTO_MIGRATE = (os.environ.get('ATTENDEASE_AUTO_MIGRATE') or '1').strip().lower() in _TRUTHY


class DevelopmentConfig(BaseConfig):
    ENV_NAME = 'development'
    REQUIRE_SECRET_KEY = False
    SESSION_COOKIE_SECURE = False
    REMEMBER_COOKIE_SECURE = False

    def __init__(self):
        super().__init__()
        # Debug is opt-in, and only ever honoured in development.
        self.DEBUG = _env_flag('FLASK_DEBUG')


class TestingConfig(BaseConfig):
    ENV_NAME = 'testing'
    TESTING = True
    REQUIRE_SECRET_KEY = False
    SESSION_COOKIE_SECURE = False
    REMEMBER_COOKIE_SECURE = False

    def __init__(self):
        super().__init__()
        # Tests always use an in-memory database, whatever DATABASE_URL says.
        self.SQLALCHEMY_DATABASE_URI = 'sqlite:///:memory:'
        # Test scripts build their schema themselves.
        self.AUTO_MIGRATE = False


class ProductionConfig(BaseConfig):
    ENV_NAME = 'production'


_CONFIGS = {
    'development': DevelopmentConfig,
    'testing': TestingConfig,
    'production': ProductionConfig,
}


def get_config(name=None):
    """Return a config instance for `name` (default: ATTENDEASE_ENV, else production)."""
    name = (name or os.environ.get('ATTENDEASE_ENV') or DEFAULT_ENV).strip().lower()
    try:
        return _CONFIGS[name]()
    except KeyError:
        valid = ', '.join(sorted(_CONFIGS))
        raise ValueError(f"Unknown ATTENDEASE_ENV '{name}'. Expected one of: {valid}.") from None
