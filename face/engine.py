"""Face engine v2 (M3-S1, AD-5): YuNet detection and SFace embeddings via OpenCV.

`FaceEngine` is the small interface the rest of the app depends on, so another
backend (for example a managed service) can sit behind it later:

    detect(image)       -> [Face]
    embed(image, face)  -> np.ndarray, shape (128,), float32, L2-normalised
    compare(a, b)       -> cosine similarity (float)

Images and embeddings are never logged: only counts, rounded scores and timings.
No match threshold is defined here; choosing and measuring one is M3-S3.
"""
import logging
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

import cv2
import numpy as np

from face.errors import FaceUnavailableError
from face.models import DETECTOR, RECOGNIZER, verify_model
from face.quality import decode_image, select_single_face

logger = logging.getLogger(__name__)

__all__ = ['Face', 'FaceEngine', 'SFaceEngine', 'Extraction', 'cosine_similarity']

# Faces below this detector score are dropped before the quality gates run.
DETECTOR_SCORE_THRESHOLD = 0.6
DETECTOR_NMS_THRESHOLD = 0.3
DETECTOR_TOP_K = 50
# Detection runs on a copy scaled down to this longest side (boxes are mapped back
# to the original pixels), which bounds detection time for large photos.
DETECT_MAX_SIDE = 1280


@dataclass(frozen=True)
class Face:
    """One detected face, in original image pixels."""
    box: tuple          # (x, y, w, h)
    score: float        # detector confidence, 0..1
    # YuNet's 15-value row (box, 5 landmarks, score), needed by SFace alignment.
    row: np.ndarray = field(repr=False, compare=False)


@dataclass(frozen=True)
class Extraction:
    """The result of FaceEngine.extract: one embedding plus the face it came from."""
    embedding: np.ndarray = field(repr=False)
    face: Face
    quality: float      # the detector score of the accepted face


def cosine_similarity(a, b):
    """Cosine similarity of two vectors. Raises ValueError for zero or mismatched vectors."""
    a = np.asarray(a, dtype=np.float32).reshape(-1)
    b = np.asarray(b, dtype=np.float32).reshape(-1)
    if a.shape != b.shape:
        raise ValueError('Embeddings have different lengths.')
    na, nb = float(np.linalg.norm(a)), float(np.linalg.norm(b))
    if na == 0.0 or nb == 0.0:
        raise ValueError('Cannot compare a zero vector.')
    return float(np.dot(a, b) / (na * nb))


class FaceEngine(ABC):
    """Interface for a face detection + embedding backend."""

    #: Stored in FaceTemplate.engine; embeddings from different engines are not comparable.
    name = None

    @abstractmethod
    def detect(self, image):
        """Return every face found in a decoded BGR image, as a list of Face."""

    @abstractmethod
    def embed(self, image, face):
        """Return the L2-normalised float32 embedding of `face` in `image`."""

    def compare(self, a, b):
        """Cosine similarity of two embeddings (higher means more similar)."""
        return cosine_similarity(a, b)

    def extract(self, image_data, max_bytes=None):
        """Decode, detect, apply the quality gates and embed the single face.

        `image_data` is a data URL, base64 string, encoded bytes or a decoded image.
        Raises FaceQualityError (see face.quality) or FaceUnavailableError.
        """
        image = decode_image(image_data, max_bytes=max_bytes)
        faces = self.detect(image)
        face = select_single_face(faces)
        return Extraction(embedding=self.embed(image, face), face=face, quality=round(face.score, 3))


class SFaceEngine(FaceEngine):
    """OpenCV YuNet (face_detection_yunet_2023mar) + SFace (face_recognition_sface_2021dec).

    Models are hash-checked and loaded on first use, once per instance. The
    OpenCV objects are not thread-safe (the detector's input size is per call),
    so calls are serialised with a lock.
    """

    name = 'sface-2021dec'

    def __init__(self, models_dir):
        self.models_dir = models_dir
        self._detector = None
        self._recognizer = None
        self._lock = threading.Lock()

    def _load(self):
        """Verify both model hashes, then create the OpenCV objects. Caller holds the lock."""
        if self._detector is not None:
            return
        started = time.monotonic()
        det_path = verify_model(self.models_dir, DETECTOR, fresh=True)
        rec_path = verify_model(self.models_dir, RECOGNIZER, fresh=True)
        try:
            detector = cv2.FaceDetectorYN.create(
                det_path, '', (320, 320),
                DETECTOR_SCORE_THRESHOLD, DETECTOR_NMS_THRESHOLD, DETECTOR_TOP_K,
            )
            recognizer = cv2.FaceRecognizerSF.create(rec_path, '')
        except cv2.error as exc:
            raise FaceUnavailableError(f'OpenCV could not load the face models: {exc.__class__.__name__}') from None
        self._detector, self._recognizer = detector, recognizer
        logger.info('Face models loaded in %.2fs', time.monotonic() - started)

    def load(self):
        """Load the models now (normally lazy). Raises FaceUnavailableError subclasses."""
        with self._lock:
            self._load()

    def detect(self, image):
        h, w = image.shape[:2]
        scale = min(1.0, DETECT_MAX_SIDE / float(max(h, w)))
        small = image if scale == 1.0 else cv2.resize(
            image, (max(1, round(w * scale)), max(1, round(h * scale))), interpolation=cv2.INTER_AREA)
        started = time.monotonic()
        with self._lock:
            self._load()
            self._detector.setInputSize((small.shape[1], small.shape[0]))
            _, raw = self._detector.detect(small)
        faces = []
        if raw is not None:
            for row in raw:
                row = row.astype(np.float32).copy()
                row[:14] /= scale  # box and landmarks back to original pixels
                faces.append(Face(box=tuple(float(v) for v in row[:4]), score=float(row[14]), row=row))
        logger.debug('Face detect: %d face(s), scores=%s, %.0f ms', len(faces),
                     [round(f.score, 3) for f in faces], (time.monotonic() - started) * 1000)
        return faces

    def embed(self, image, face):
        started = time.monotonic()
        with self._lock:
            self._load()
            aligned = self._recognizer.alignCrop(image, face.row.reshape(1, -1))
            feature = self._recognizer.feature(aligned)
        vec = np.asarray(feature, dtype=np.float32).reshape(-1).copy()
        norm = float(np.linalg.norm(vec))
        if norm == 0.0 or not np.isfinite(norm):
            raise FaceUnavailableError('The face model returned an empty embedding.')
        vec /= norm
        logger.debug('Face embed: %.0f ms', (time.monotonic() - started) * 1000)
        return vec
