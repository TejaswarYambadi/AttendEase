"""Image decoding and quality gates for face enrollment and matching (M3-S1).

Every gate lives here so the rules are defined in one place:
  - the image decodes, and its encoded size is within the request size limit (M1-S3);
  - exactly one face with detection score >= MIN_DETECTION_SCORE;
  - that face's box is at least MIN_FACE_SIZE_PX on its short side.

A failure raises FaceQualityError(code, message). Codes are stable:
  bad_image, too_large, no_face, multiple_faces, too_small.
"""
import base64
import binascii

import cv2
import numpy as np

from face.errors import FaceQualityError

__all__ = [
    'FaceQualityError', 'MIN_DETECTION_SCORE', 'MIN_FACE_SIZE_PX', 'DEFAULT_MAX_IMAGE_BYTES',
    'MAX_IMAGE_PIXELS', 'decode_image', 'select_single_face',
    'BAD_IMAGE', 'TOO_LARGE', 'NO_FACE', 'MULTIPLE_FACES', 'TOO_SMALL',
]

MIN_DETECTION_SCORE = 0.9
MIN_FACE_SIZE_PX = 80
# Same as config.BaseConfig.MAX_CONTENT_LENGTH; the app's configured value wins when available.
DEFAULT_MAX_IMAGE_BYTES = 4 * 1024 * 1024
# Upper bound on decoded pixels (about a 6000x4000 photo), to bound memory and detection time.
MAX_IMAGE_PIXELS = 25_000_000

BAD_IMAGE = 'bad_image'
TOO_LARGE = 'too_large'
NO_FACE = 'no_face'
MULTIPLE_FACES = 'multiple_faces'
TOO_SMALL = 'too_small'


def _max_image_bytes(max_bytes):
    if max_bytes:
        return int(max_bytes)
    try:
        from flask import current_app
        return int(current_app.config.get('MAX_CONTENT_LENGTH') or DEFAULT_MAX_IMAGE_BYTES)
    except RuntimeError:  # no app context
        return DEFAULT_MAX_IMAGE_BYTES


def _to_bytes(data, limit):
    """bytes from a data URL, a bare base64 string or raw bytes. Never logs the content."""
    if isinstance(data, (bytes, bytearray, memoryview)):
        raw = bytes(data)
    elif isinstance(data, str):
        text = data.strip()
        if text.startswith('data:'):
            header, sep, text = text.partition(',')
            if not sep or ';base64' not in header:
                raise FaceQualityError(BAD_IMAGE, 'The image is not a base64 data URL.')
        # base64 is 4/3 the size of the bytes; refuse before decoding something huge.
        if len(text) > (limit * 4) // 3 + 8:
            raise FaceQualityError(TOO_LARGE, 'The image is too large.')
        try:
            raw = base64.b64decode(text, validate=True)
        except (binascii.Error, ValueError):
            raise FaceQualityError(BAD_IMAGE, 'The image could not be decoded.') from None
    else:
        raise FaceQualityError(BAD_IMAGE, 'Unsupported image input.')
    if not raw:
        raise FaceQualityError(BAD_IMAGE, 'The image is empty.')
    if len(raw) > limit:
        raise FaceQualityError(TOO_LARGE, 'The image is too large.')
    return raw


def decode_image(data, max_bytes=None):
    """Decode an image into a 3-channel BGR uint8 array.

    `data` may be a data URL, a base64 string, encoded bytes (JPEG/PNG...) or an
    already-decoded numpy image. Raises FaceQualityError(bad_image | too_large).
    """
    if isinstance(data, np.ndarray):
        img = data
    else:
        raw = _to_bytes(data, _max_image_bytes(max_bytes))
        try:
            img = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
        except cv2.error:
            img = None
        if img is None:
            raise FaceQualityError(BAD_IMAGE, 'The image could not be decoded.')

    if img.dtype != np.uint8 or img.ndim not in (2, 3) or img.size == 0:
        raise FaceQualityError(BAD_IMAGE, 'Unsupported image format.')
    if img.shape[0] * img.shape[1] > MAX_IMAGE_PIXELS:
        raise FaceQualityError(TOO_LARGE, 'The image has too many pixels.')
    if img.ndim == 2:
        img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
    elif img.shape[2] == 4:
        img = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)
    elif img.shape[2] != 3:
        raise FaceQualityError(BAD_IMAGE, 'Unsupported image format.')
    return img


def select_single_face(faces):
    """Apply the face gates to detector output and return the one acceptable face.

    `faces` is a list of objects with `.score` and `.box` (x, y, w, h).
    """
    confident = [f for f in faces if f.score >= MIN_DETECTION_SCORE]
    if not confident:
        if faces:
            raise FaceQualityError(NO_FACE, 'No clear face was found. Face the camera in good light.')
        raise FaceQualityError(NO_FACE, 'No face was found in the image.')
    if len(confident) > 1:
        raise FaceQualityError(MULTIPLE_FACES, 'More than one face is in the image. Only one person should be in view.')
    face = confident[0]
    _, _, w, h = face.box
    if min(w, h) < MIN_FACE_SIZE_PX:
        raise FaceQualityError(TOO_SMALL, 'The face is too small. Move closer to the camera.')
    return face
