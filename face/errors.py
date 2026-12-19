"""Exceptions raised by the face engine (M3-S1).

Messages never contain image data, embeddings or key material.
"""


class FaceError(Exception):
    """Base class for every face-engine error."""


class FaceUnavailableError(FaceError):
    """Face features cannot be used: no data key, or the models are missing or invalid."""


class FaceKeyError(FaceUnavailableError):
    """FACE_DATA_KEY is missing or is not a valid Fernet key."""


class ModelMissingError(FaceUnavailableError):
    """A model file is not present. Run `flask face-models download`."""


class ModelIntegrityError(FaceUnavailableError):
    """A model file's SHA-256 does not match the pinned hash."""


class ModelDownloadError(FaceError):
    """A model download failed; no partial file is left behind."""


class FaceDataKeyMismatch(FaceError):
    """Stored face data could not be decrypted with the current key."""

    def __init__(self, message='face data key mismatch'):
        super().__init__(message)


class FaceQualityError(FaceError):
    """An image failed a quality gate. `code` is a stable machine-readable value."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message

    def __repr__(self):
        return f"FaceQualityError(code={self.code!r}, message={self.message!r})"
