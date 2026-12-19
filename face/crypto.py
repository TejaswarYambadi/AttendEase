"""Encryption of face embeddings at rest (M3-S1).

Embeddings are stored as Fernet tokens (AES-128-CBC + HMAC-SHA256, from the
`cryptography` package) over the vector's little-endian float32 bytes.
The key is FACE_DATA_KEY from the environment or, when that is unset, the copy
an administrator generated in Admin > System (stored in the `setting` table,
M3-S5; see services.settings.face_data_key). It is never generated silently,
logged or returned in a response; `flask face-key generate` prints a new one to
stdout for operators who prefer the environment.
"""
import numpy as np
from cryptography.fernet import Fernet, InvalidToken

from face.errors import FaceDataKeyMismatch, FaceKeyError

EMBEDDING_DIM = 128
_DTYPE = np.dtype('<f4')  # fixed byte order, so ciphertext is portable between hosts

__all__ = ['EMBEDDING_DIM', 'generate_key', 'load_key', 'encrypt_embedding', 'decrypt_embedding']


def generate_key():
    """A new Fernet key as text. The caller decides where it goes; this never stores it."""
    return Fernet.generate_key().decode('ascii')


def _configured_key():
    """The app's key: environment first, then the database copy (None outside an app context)."""
    try:
        from flask import current_app
        current_app.config  # noqa: B018  (raises RuntimeError without an app context)
    except RuntimeError:
        return None
    from services.settings import face_data_key
    return face_data_key()


def load_key(key=None):
    """Return a Fernet for `key`, or for the app's configured face data key.

    Raises FaceKeyError when the key is missing or malformed (the key is not echoed).
    """
    if key is None:
        key = _configured_key()
    if not key:
        raise FaceKeyError(
            "Face attendance is not set up yet: the face data key is missing. "
            "An administrator can create one in Admin > System."
        )
    try:
        return Fernet(key.encode('ascii') if isinstance(key, str) else key)
    except (ValueError, TypeError, UnicodeEncodeError):
        raise FaceKeyError("The face data key is not a valid Fernet key (32 url-safe base64-encoded bytes).") from None


def _as_embedding(embedding):
    vec = np.asarray(embedding, dtype=np.float32).reshape(-1)
    if vec.shape != (EMBEDDING_DIM,):
        raise ValueError(f"Expected a {EMBEDDING_DIM}-d embedding, got {vec.shape[0]} values.")
    if not np.all(np.isfinite(vec)):
        raise ValueError("Embedding contains non-finite values.")
    return vec


def encrypt_embedding(embedding, key=None):
    """Encrypt a 128-d embedding. Returns the Fernet token as bytes."""
    vec = _as_embedding(embedding)
    return load_key(key).encrypt(vec.astype(_DTYPE).tobytes())


def decrypt_embedding(ciphertext, key=None):
    """Decrypt a token from encrypt_embedding into a float32 vector of shape (128,).

    Raises FaceDataKeyMismatch when the key is wrong or the token was altered.
    """
    fernet = load_key(key)
    if isinstance(ciphertext, memoryview):
        ciphertext = ciphertext.tobytes()
    try:
        raw = fernet.decrypt(ciphertext)
    except (InvalidToken, TypeError):
        raise FaceDataKeyMismatch() from None
    if len(raw) != EMBEDDING_DIM * _DTYPE.itemsize:
        raise FaceDataKeyMismatch("face data is not a valid embedding")
    return np.frombuffer(raw, dtype=_DTYPE).astype(np.float32)
