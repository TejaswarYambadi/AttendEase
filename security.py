"""Authentication helpers: safe redirect targets, login throttling and
registration input validation.

Nothing here logs passwords, tokens or other credentials.
"""
import re
import secrets
import threading
import time
from collections import deque
from urllib.parse import urlsplit

# ---------------------------------------------------------------------------
# Safe `next` redirects
# ---------------------------------------------------------------------------


def is_safe_next(url):
    """Return True only for a same-site, relative path such as '/student/attendance'.

    Rejects absolute URLs ('https://evil.example/x'), scheme-relative URLs
    ('//evil.example'), backslash tricks ('/\\evil', which browsers treat as
    '//evil'), pseudo-schemes ('javascript:...') and anything containing
    control characters.
    """
    if not url or not isinstance(url, str):
        return False
    # Browsers strip tabs/newlines and treat '\' like '/', so refuse them outright.
    if any(ch in url for ch in ('\\', '\t', '\r', '\n')) or any(ord(ch) < 32 for ch in url):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme or parts.netloc:
        return False
    return url.startswith('/') and not url.startswith('//')


# ---------------------------------------------------------------------------
# Login throttling
# ---------------------------------------------------------------------------


class LoginThrottle:
    """Counts failed logins per (ip, username) in process memory.

    After `max_failures` failures within `window` seconds the key is locked for
    `lockout` seconds; while locked, every attempt is refused, even one with the
    correct password. A successful login clears the key.

    Per-process only: each worker keeps its own counters and they reset on
    restart. That is fine for today's single-process deployment; a multi-worker
    production deployment must move this to a shared store (e.g. Redis /
    ElastiCache) or a limiter such as Flask-Limiter with shared storage.
    """

    # Upper bound on tracked keys so a flood of distinct usernames cannot grow
    # memory without limit; expired entries are pruned first.
    MAX_KEYS = 10000

    def __init__(self, max_failures=5, window=900, lockout=900, clock=time.monotonic):
        self.max_failures = max_failures
        self.window = window
        self.lockout = lockout
        self._clock = clock
        self._failures = {}      # key -> deque of failure timestamps
        self._locked_until = {}  # key -> timestamp
        self._lock = threading.Lock()

    @staticmethod
    def make_key(ip, username):
        return (ip or 'unknown', (username or '').strip().lower())

    def _expire(self, key, now):
        """Lazily drop stale failures and finished lockouts for one key."""
        until = self._locked_until.get(key)
        if until is not None and until <= now:
            del self._locked_until[key]
            self._failures.pop(key, None)
        failures = self._failures.get(key)
        if failures is not None:
            while failures and failures[0] <= now - self.window:
                failures.popleft()
            if not failures:
                del self._failures[key]

    def _prune_all(self, now):
        for key in list(self._failures.keys() | self._locked_until.keys()):
            self._expire(key, now)

    def is_locked(self, ip, username):
        key = self.make_key(ip, username)
        with self._lock:
            now = self._clock()
            self._expire(key, now)
            return key in self._locked_until

    def record_failure(self, ip, username):
        """Record a failed attempt; returns True if the key is now locked."""
        key = self.make_key(ip, username)
        with self._lock:
            now = self._clock()
            self._expire(key, now)
            if key in self._locked_until:
                return True
            if key not in self._failures and len(self._failures) >= self.MAX_KEYS:
                self._prune_all(now)
                if len(self._failures) >= self.MAX_KEYS:
                    # Still full: drop the oldest-tracked key rather than grow.
                    self._failures.pop(next(iter(self._failures)))
            failures = self._failures.setdefault(key, deque())
            failures.append(now)
            if len(failures) >= self.max_failures:
                self._locked_until[key] = now + self.lockout
                return True
            return False

    def reset(self, ip, username):
        key = self.make_key(ip, username)
        with self._lock:
            self._failures.pop(key, None)
            self._locked_until.pop(key, None)


def init_login_throttle(app):
    """Attach a LoginThrottle to `app.extensions` using the app's config."""
    app.extensions['login_throttle'] = LoginThrottle(
        max_failures=app.config.get('LOGIN_THROTTLE_MAX_FAILURES', 5),
        window=app.config.get('LOGIN_THROTTLE_WINDOW_SECONDS', 900),
        lockout=app.config.get('LOGIN_THROTTLE_LOCKOUT_SECONDS', 900),
    )


# ---------------------------------------------------------------------------
# Registration validation
# ---------------------------------------------------------------------------

USERNAME_RE = re.compile(r'^[A-Za-z0-9_.-]{3,64}$')
# Shape check only (local@domain.tld); deliverability is not verified.
EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')
EMAIL_MAX_LENGTH = 120
MIN_PASSWORD_LENGTH = 10


def validate_identity(username, email):
    """Username and email rules only (used when editing an account)."""
    errors = []
    if not username or not USERNAME_RE.fullmatch(username):
        errors.append('Username must be 3-64 characters: letters, digits, "_", "." or "-".')
    if not email or len(email) > EMAIL_MAX_LENGTH or not EMAIL_RE.fullmatch(email):
        errors.append(f'Enter a valid email address (at most {EMAIL_MAX_LENGTH} characters).')
    return errors


FULL_NAME_MAX_LENGTH = 100


def clean_full_name(raw):
    """Normalise an optional full name (M2-S5): trim and collapse whitespace.

    Returns (value, errors); value is None when the name is empty.
    """
    value = ' '.join((raw or '').split())
    if len(value) > FULL_NAME_MAX_LENGTH:
        return value, [f'Full name must be at most {FULL_NAME_MAX_LENGTH} characters.']
    return value or None, []


def validate_password(password, confirm_password):
    """Password policy (>= MIN_PASSWORD_LENGTH, letters and digits) plus confirmation."""
    if (not password or len(password) < MIN_PASSWORD_LENGTH
            or not any(c.isalpha() for c in password)
            or not any(c.isdigit() for c in password)):
        return [
            f'Password must be at least {MIN_PASSWORD_LENGTH} characters and contain both letters and digits.'
        ]
    if password != confirm_password:
        return ['Passwords do not match.']
    return []


def validate_registration(username, email, password, confirm_password):
    """Return a list of user-facing error messages (empty when the input is valid).

    Callers should pass stripped username/email. Messages never echo the password.
    """
    return validate_identity(username, email) + validate_password(password, confirm_password)


TEMP_PASSWORD_LENGTH = 14
# No look-alike characters (0/O, 1/l/I) so a password read off the screen is typed correctly.
_TEMP_LETTERS = 'abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ'
_TEMP_DIGITS = '23456789'


def generate_temp_password(length=TEMP_PASSWORD_LENGTH):
    """Random password that always satisfies validate_password (letters and digits)."""
    alphabet = _TEMP_LETTERS + _TEMP_DIGITS
    while True:
        candidate = ''.join(secrets.choice(alphabet) for _ in range(length))
        if not validate_password(candidate, candidate):
            return candidate
