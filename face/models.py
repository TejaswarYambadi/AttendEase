"""Model files for the face engine: pinned hashes, download and verification (M3-S1).

The ONNX models come from OpenCV Zoo. Each file is checked against a pinned
SHA-256 before it is used; a file that does not match is refused.
Models live in FACE_MODELS_DIR (default: <instance>/models, gitignored).
"""
import hashlib
import logging
import os
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from face.errors import ModelDownloadError, ModelIntegrityError, ModelMissingError

logger = logging.getLogger(__name__)

__all__ = [
    'MODELS', 'DETECTOR', 'RECOGNIZER', 'ModelSpec',
    'ModelIntegrityError', 'ModelMissingError', 'ModelDownloadError',
    'sha256_file', 'model_path', 'verify_model', 'verify_models', 'download_models',
    'resolve_models_dir',
]

_ZOO = 'https://github.com/opencv/opencv_zoo/raw/main/models'
_CHUNK = 1024 * 1024
DOWNLOAD_TIMEOUT_SECONDS = 60


@dataclass(frozen=True)
class ModelSpec:
    key: str
    filename: str
    url: str
    sha256: str  # uppercase hex
    size: int    # bytes


DETECTOR = ModelSpec(
    key='detector',
    filename='face_detection_yunet_2023mar.onnx',
    url=f'{_ZOO}/face_detection_yunet/face_detection_yunet_2023mar.onnx',
    sha256='8F2383E4DD3CFBB4553EA8718107FC0423210DC964F9F4280604804ED2552FA4',
    size=232_589,
)
RECOGNIZER = ModelSpec(
    key='recognizer',
    filename='face_recognition_sface_2021dec.onnx',
    url=f'{_ZOO}/face_recognition_sface/face_recognition_sface_2021dec.onnx',
    sha256='0BA9FBFA01B5270C96627C4EF784DA859931E02F04419C829E83484087C34E79',
    size=38_696_353,
)
MODELS = (DETECTOR, RECOGNIZER)

# (path, size, mtime_ns) -> sha256, so repeated checks do not re-hash an unchanged file.
_hash_cache = {}


def resolve_models_dir(app):
    """FACE_MODELS_DIR from the app config, else <instance>/models. Relative paths are
    resolved against the app's root folder."""
    configured = app.config.get('FACE_MODELS_DIR')
    if not configured:
        return os.path.join(app.instance_path, 'models')
    if not os.path.isabs(configured):
        return os.path.join(app.root_path, configured)
    return configured


def model_path(models_dir, spec):
    return os.path.join(models_dir, spec.filename)


def sha256_file(path, fresh=False):
    """Uppercase hex SHA-256 of a file. Cached by path, size and mtime unless fresh=True."""
    st = os.stat(path)
    cache_key = (os.path.abspath(path), st.st_size, st.st_mtime_ns)
    cached = None if fresh else _hash_cache.get(cache_key)
    if cached:
        return cached
    digest = hashlib.sha256()
    with open(path, 'rb') as fh:
        for chunk in iter(lambda: fh.read(_CHUNK), b''):
            digest.update(chunk)
    value = digest.hexdigest().upper()
    _hash_cache[cache_key] = value
    return value


def verify_model(models_dir, spec, fresh=False):
    """Return the model's path if it exists and matches its pinned hash.

    fresh=True always re-hashes the file (used right before loading it).
    Raises ModelMissingError or ModelIntegrityError.
    """
    path = model_path(models_dir, spec)
    if not os.path.isfile(path):
        raise ModelMissingError(
            f"Face model '{spec.filename}' is missing from {models_dir}. Download them in Admin > System (or run 'flask face-models download')."
        )
    actual = sha256_file(path, fresh=fresh)
    if actual != spec.sha256:
        raise ModelIntegrityError(
            f"Face model '{spec.filename}' failed its SHA-256 check and will not be loaded. "
            "Repair it in Admin > System (or run 'flask face-models download')."
        )
    return path


def verify_models(models_dir):
    """{filename: 'ok' | 'missing' | 'mismatch'} for every pinned model. Never raises for those states."""
    result = {}
    for spec in MODELS:
        try:
            verify_model(models_dir, spec)
            result[spec.filename] = 'ok'
        except ModelMissingError:
            result[spec.filename] = 'missing'
        except ModelIntegrityError:
            result[spec.filename] = 'mismatch'
    return result


def _download_one(spec, models_dir, timeout, progress=None):
    """Stream one model to a temp file in models_dir, verify it, then move it into place.

    The temp file is deleted on any failure, so no partial or unverified file is left.
    progress(filename, bytes_received, expected_bytes) is called after each chunk if given.
    """
    if not spec.url.startswith('https://'):
        raise ModelDownloadError(f"Refusing a non-HTTPS model URL for '{spec.filename}'.")
    fd, tmp_path = tempfile.mkstemp(prefix=spec.filename + '.', suffix='.part', dir=models_dir)
    started = time.monotonic()
    try:
        digest = hashlib.sha256()
        received = 0
        request = urllib.request.Request(spec.url, headers={'User-Agent': 'attendease-model-fetch'})
        with os.fdopen(fd, 'wb') as out, urllib.request.urlopen(request, timeout=timeout) as resp:
            while True:
                chunk = resp.read(_CHUNK)
                if not chunk:
                    break
                received += len(chunk)
                # A file larger than the pinned size cannot match; stop early.
                if received > spec.size:
                    raise ModelIntegrityError(
                        f"Download of '{spec.filename}' is larger than expected; discarded."
                    )
                digest.update(chunk)
                out.write(chunk)
                if progress is not None:
                    progress(spec.filename, received, spec.size)
        if digest.hexdigest().upper() != spec.sha256:
            raise ModelIntegrityError(
                f"Downloaded '{spec.filename}' does not match its pinned SHA-256; discarded."
            )
        os.replace(tmp_path, model_path(models_dir, spec))
        logger.info("Downloaded face model %s (%d bytes, %.1fs)",
                    spec.filename, received, time.monotonic() - started)
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        _remove_quietly(tmp_path)
        raise ModelDownloadError(
            f"Could not download '{spec.filename}': {exc.__class__.__name__}. "
            "Check the network connection and try again."
        ) from exc
    except BaseException:
        _remove_quietly(tmp_path)
        raise


def _remove_quietly(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError:
        logger.warning("Could not remove temporary model file %s", path)


def download_models(models_dir, force=False, timeout=DOWNLOAD_TIMEOUT_SECONDS, progress=None):
    """Ensure every pinned model is in models_dir and verified.

    A model that is already present and verified is skipped (a rerun is a no-op)
    unless force=True. A present but mismatched file is replaced by a fresh download.
    Returns {filename: 'present' | 'downloaded'}.
    Raises ModelDownloadError or ModelIntegrityError; existing good files are kept.
    progress(filename, bytes_received, expected_bytes) reports download progress (web job, M3-S5).
    """
    try:
        os.makedirs(models_dir, exist_ok=True)
    except OSError as exc:
        raise ModelDownloadError(f"Could not create the models folder: {exc.__class__.__name__}") from exc
    result = {}
    for spec in MODELS:
        if not force:
            try:
                verify_model(models_dir, spec)
                result[spec.filename] = 'present'
                continue
            except (ModelMissingError, ModelIntegrityError):
                pass
        _download_one(spec, models_dir, timeout, progress)
        verify_model(models_dir, spec, fresh=True)  # re-check the file now in place
        result[spec.filename] = 'downloaded'
    return result
