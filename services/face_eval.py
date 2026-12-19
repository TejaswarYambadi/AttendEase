"""Face engine accuracy evaluation (M3-S3 `flask face-eval`, M3-S5 Admin > Face evaluation).

`evaluate(models_dir, directory, threshold, margin)` embeds every image of a labelled folder
(<directory>/<person>/<image>) that passes the quality gates and scores every image pair:
same-person pairs are genuine, different-person pairs impostor.

    FAR = impostor pairs scoring >= threshold / impostor pairs
    FRR = genuine pairs scoring  <  threshold / genuine pairs

The returned report holds aggregates only: counts, rates, score summaries and caveats. Images,
embeddings, file and folder names are never stored, logged or returned. Needs the face models,
not the face data key. Shared by the CLI and the web page, so both report the same numbers.
"""
import os
import re
import shutil
import time
import zipfile

import numpy as np

from face.engine import SFaceEngine
from face.errors import FaceQualityError

IMAGE_EXTENSIONS = ('.jpg', '.jpeg', '.png', '.bmp', '.webp')
# Larger than the web upload limit: evaluation photos may come straight from a camera.
MAX_IMAGE_BYTES = 32 * 1024 * 1024
SWEEP = tuple(round(0.20 + 0.05 * i, 2) for i in range(11))  # 0.20 .. 0.70
BLOCK_ROWS = 512


class EvalLayoutError(ValueError):
    """The folder does not have the <person>/<image> layout with enough images."""


class EvalDataError(ValueError):
    """Too few images passed the quality gates to evaluate anything."""


class ZipRejected(ValueError):
    """The uploaded ZIP is unsafe or not a labelled image set; the message is shown to the admin."""


# Web upload limits (M3-S5): the ZIP itself, and guards against zip bombs and zip-slip.
ZIP_MAX_UPLOAD_BYTES = 50 * 1024 * 1024
ZIP_MAX_ENTRIES = 2000
ZIP_MAX_TOTAL_BYTES = 300 * 1024 * 1024      # sum of uncompressed images
ZIP_MAX_RATIO = 100                          # uncompressed / compressed, per entry (>1 MB entries)
_ZIP_IGNORED_NAMES = {'.ds_store', 'thumbs.db', 'desktop.ini'}
_DRIVE_RE = re.compile(r'^[A-Za-z]:')
_CHUNK = 1024 * 1024


def _zip_entries(zf):
    """Validate every entry; return [(person, info)] for the images. Raises ZipRejected."""
    infos = zf.infolist()
    if len(infos) > ZIP_MAX_ENTRIES:
        raise ZipRejected(f'The ZIP has too many files ({len(infos)}); the limit is {ZIP_MAX_ENTRIES}.')
    files = []
    for info in infos:
        name = info.filename
        if ('\\' in name or '\x00' in name or name.startswith('/') or _DRIVE_RE.match(name)
                or any(part in ('..', '.') for part in name.split('/'))):
            raise ZipRejected('The ZIP has files with unsafe folder names, so it was rejected.')
        if info.is_dir():
            continue
        parts = [p for p in name.split('/') if p]
        leaf = parts[-1].lower()
        if parts[0] == '__MACOSX' or leaf in _ZIP_IGNORED_NAMES or leaf.startswith('._'):
            continue  # operating-system clutter, never extracted
        if info.flag_bits & 0x1:
            raise ZipRejected('The ZIP is password-protected. Upload a ZIP without a password.')
        if (info.external_attr >> 16) & 0o170000 == 0o120000:
            raise ZipRejected('The ZIP contains a shortcut (link), so it was rejected.')
        if not leaf.endswith(IMAGE_EXTENSIONS):
            raise ZipRejected(f'The ZIP contains a file that is not a photo (only {", ".join(IMAGE_EXTENSIONS)}).')
        if info.file_size > MAX_IMAGE_BYTES:
            raise ZipRejected(f'A photo in the ZIP is larger than {MAX_IMAGE_BYTES // (1024 * 1024)} MB.')
        if info.file_size > _CHUNK and info.file_size > ZIP_MAX_RATIO * max(info.compress_size, 1):
            raise ZipRejected('The ZIP looks unsafe (it unpacks to far more than its size), so it was rejected.')
        files.append((parts, info))
    if not files:
        raise ZipRejected('The ZIP has no photos in it.')
    depths = {len(parts) for parts, _ in files}
    if depths == {3} and len({parts[0] for parts, _ in files}) == 1:
        files = [(parts[1:], info) for parts, info in files]   # one wrapping folder: strip it
    elif depths != {2}:
        raise ZipRejected('Put one folder per person in the ZIP, with their photos inside (person/photo.jpg). '
                          'All of it may sit in one main folder, but no loose photos and no deeper folders.')
    if sum(info.file_size for _, info in files) > ZIP_MAX_TOTAL_BYTES:
        raise ZipRejected(f'The photos in the ZIP add up to more than {ZIP_MAX_TOTAL_BYTES // (1024 * 1024)} MB '
                          'once unpacked.')
    return [(parts[0], info) for parts, info in files]


def check_zip(zip_path):
    """Validate an uploaded ZIP without extracting it (the upload request answers at once).
    Returns the number of images. Raises ZipRejected."""
    try:
        zf = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError):
        raise ZipRejected('This file is not a valid ZIP file.') from None
    with zf:
        return len(_zip_entries(zf))


def extract_zip(zip_path, dest_dir):
    """Extract a labelled image ZIP safely. Returns (people, images).

    Nothing from the archive's names reaches the file system: each person becomes
    dest_dir/pNNNNN and each image NNNNNN<ext>. Sizes are re-checked while streaming, so
    a lying header cannot exceed the limits. Raises ZipRejected.
    """
    try:
        zf = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError):
        raise ZipRejected('This file is not a valid ZIP file.') from None
    with zf:
        files = _zip_entries(zf)
        person_ids, written_total = {}, 0
        for index, (person, info) in enumerate(files):
            pid = person_ids.setdefault(person, len(person_ids))
            folder = os.path.join(dest_dir, f'p{pid:05d}')
            os.makedirs(folder, exist_ok=True)
            ext = os.path.splitext(info.filename)[1].lower()
            written = 0
            try:
                with zf.open(info) as src, open(os.path.join(folder, f'{index:06d}{ext}'), 'wb') as dst:
                    while True:
                        chunk = src.read(_CHUNK)
                        if not chunk:
                            break
                        written += len(chunk)
                        written_total += len(chunk)
                        if (written > info.file_size or written > MAX_IMAGE_BYTES
                                or written_total > ZIP_MAX_TOTAL_BYTES):
                            raise ZipRejected('A file in the ZIP is bigger than it claims to be, '
                                              'so the ZIP was rejected.')
                        dst.write(chunk)
            except (zipfile.BadZipFile, zipfile.LargeZipFile, EOFError, NotImplementedError, RuntimeError):
                raise ZipRejected("The ZIP is damaged or was made in a way we can't open.") from None
    return len(person_ids), len(files)


def eval_zip_job(job, workdir, zip_path, models_dir, threshold, margin):
    """Background job (services.system.start_job): extract, evaluate, then delete everything.

    The temp folder (ZIP and images) is removed as soon as the run ends, success or not;
    the returned report holds aggregates only.
    """
    try:
        job.message = 'Checking and unpacking the ZIP...'
        images_dir = os.path.join(workdir, 'images')
        os.makedirs(images_dir, exist_ok=True)
        extract_zip(zip_path, images_dir)
        os.remove(zip_path)

        def progress(done, total):
            job.percent = min(95, int(95 * done / max(total, 1)))
            job.message = f'Checking photos: {done} of {total}'

        job.message = 'Getting face recognition ready...'
        report = evaluate(models_dir, images_dir, threshold, margin, progress=progress)
        job.message = 'Test finished. The uploaded photos were deleted.'
        return report
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def collect(directory):
    """{person: [image paths]} from <directory>/<person>/<image>. Raises EvalLayoutError on a bad layout."""
    people = {}
    for entry in sorted(os.listdir(directory)):
        folder = os.path.join(directory, entry)
        if not os.path.isdir(folder):
            continue
        images = sorted(os.path.join(folder, name) for name in os.listdir(folder)
                        if name.lower().endswith(IMAGE_EXTENSIONS)
                        and os.path.isfile(os.path.join(folder, name)))
        if images:
            people[entry] = images
    eligible = [p for p, imgs in people.items() if len(imgs) >= 2]
    if len(eligible) < 2:
        raise EvalLayoutError(
            "Each person needs their own folder with at least 2 photos "
            f"({', '.join(IMAGE_EXTENSIONS)}), and you need at least 2 people (<folder>/<person>/<photo>.jpg). "
            f"Found {len(people)} person folder(s) with photos, {len(eligible)} with 2 or more."
        )
    return people


def embed(engine, people, progress=None):
    """Embed every image that passes the quality gates. Returns (labels, matrix, skipped-by-code).

    Images are read into memory one at a time and dropped right away; nothing is written.
    progress(done, total) is called after each image if given.
    """
    total = sum(len(paths) for paths in people.values())
    labels, vectors, skipped, done = [], [], {}, 0
    for index, (_person, paths) in enumerate(sorted(people.items())):
        for path in paths:
            try:
                with open(path, 'rb') as handle:
                    raw = handle.read(MAX_IMAGE_BYTES + 1)
                extraction = engine.extract(raw, max_bytes=MAX_IMAGE_BYTES)
            except FaceQualityError as exc:
                skipped[exc.code] = skipped.get(exc.code, 0) + 1
            except OSError:
                skipped['unreadable_file'] = skipped.get('unreadable_file', 0) + 1
            else:
                labels.append(index)
                vectors.append(extraction.embedding)
            done += 1
            if progress is not None:
                progress(done, total)
    matrix = np.vstack(vectors).astype(np.float32) if vectors else np.zeros((0, 128), np.float32)
    if len(matrix):
        matrix /= np.linalg.norm(matrix, axis=1, keepdims=True)
    return np.asarray(labels, dtype=np.int64), matrix, skipped


def scores(labels, matrix, thresholds):
    """Pairwise cosine over every unordered image pair, split into genuine (same person) and
    impostor (different people). Returns counts at or above each threshold plus summaries.

    Impostor scores are counted block by block, so memory stays bounded for large sets.
    """
    thresholds = np.asarray(thresholds, dtype=np.float64)
    genuine = []
    imp_total, imp_at = 0, np.zeros(len(thresholds), dtype=np.int64)
    imp_min, imp_max, imp_sum = None, None, 0.0
    n = len(labels)
    for start in range(0, n, BLOCK_ROWS):
        stop = min(n, start + BLOCK_ROWS)
        sims = matrix[start:stop] @ matrix.T
        rows = np.arange(start, stop)[:, None]
        upper = np.arange(n)[None, :] > rows          # each unordered pair once, no self-pairs
        same = labels[start:stop, None] == labels[None, :]
        genuine.append(sims[upper & same])
        imp = sims[upper & ~same].astype(np.float64)
        if imp.size:
            imp_total += imp.size
            imp_at += (imp[:, None] >= thresholds[None, :]).sum(axis=0)
            imp_min = float(imp.min()) if imp_min is None else min(imp_min, float(imp.min()))
            imp_max = float(imp.max()) if imp_max is None else max(imp_max, float(imp.max()))
            imp_sum += float(imp.sum())
    gen = np.concatenate(genuine).astype(np.float64) if genuine else np.zeros(0)
    gen_below = np.array([int((gen < t).sum()) for t in thresholds], dtype=np.int64)
    return {
        'genuine_pairs': int(gen.size), 'impostor_pairs': imp_total,
        'genuine_below': gen_below, 'impostor_at_or_above': imp_at,
        'genuine_summary': (float(gen.min()), float(gen.mean()), float(gen.max())) if gen.size else None,
        'impostor_summary': (imp_min, imp_sum / imp_total, imp_max) if imp_total else None,
    }


def rate(count, total):
    """count/total as a fraction, or None when there are no pairs."""
    return (count / total) if total else None


def fmt_rate(count, total):
    if not total:
        return 'n/a (no pairs)'
    return f'{100.0 * count / total:.3f}% ({count}/{total})'


def evaluate(models_dir, directory, threshold, margin, progress=None):
    """Run the evaluation and return an aggregate-only report (dict).

    Raises EvalLayoutError (bad folder layout), EvalDataError (too few usable images) or
    face.FaceUnavailableError (models missing or failing their hash check).
    """
    people = collect(directory)
    engine = SFaceEngine(models_dir)
    engine.load()

    started = time.monotonic()
    labels, matrix, skipped = embed(engine, people, progress=progress)
    found = sum(len(paths) for paths in people.values())
    per_person = np.bincount(labels, minlength=len(people)) if len(labels) else np.zeros(len(people), int)
    usable_people = int((per_person >= 2).sum())
    if usable_people < 2:
        skipped_text = ', '.join(f'{code} {count}' for code, count in sorted(skipped.items())) or 'none'
        raise EvalDataError(
            f"Only {usable_people} person folder(s) have 2 or more clear enough photos "
            f"(skipped: {skipped_text}). There is nothing to test.")

    threshold = round(float(threshold), 4)
    thresholds = sorted(set(SWEEP) | {threshold})
    result = scores(labels, matrix, thresholds)
    gp, ip = result['genuine_pairs'], result['impostor_pairs']
    sweep = []
    for i, t in enumerate(thresholds):
        fa, fr = int(result['impostor_at_or_above'][i]), int(result['genuine_below'][i])
        sweep.append({'threshold': t, 'false_accepts': fa, 'far': rate(fa, ip),
                      'false_rejects': fr, 'frr': rate(fr, gp), 'selected': t == threshold})
    at = thresholds.index(threshold)

    caveats = [
        f'These results only apply to these photos ({len(labels)} photos, {usable_people} people). '
        'Other people, cameras or lighting may give different results.',
    ]
    if ip:
        caveats.append(f'Even 0 wrong matches in {ip} comparisons does not mean it never happens: '
                       f'the real rate could still be up to about {100.0 * 3 / ip:.3f}%.')
    if gp:
        caveats.append(f'Even 0 missed matches in {gp} comparisons does not mean it never happens: '
                       f'the real rate could still be up to about {100.0 * 3 / gp:.3f}%.')
    caveats += [
        "This test compares photo with photo. In class, the camera picture is compared with each student's "
        f'3 saved face samples and must also be clearly closer than the next student (gap {margin:.3f}), '
        'so results in class will differ.',
        'Photos of the same person are alike, so a small set of photos gives less reliable results.',
        'This test does not check for a real, live person: the camera can be fooled by a photo.',
    ]
    return {
        'engine': engine.name,
        'images_found': found,
        'person_folders': len(people),
        'images_used': len(labels),
        'usable_people': usable_people,
        'skipped': dict(sorted(skipped.items())),
        'images_skipped': found - len(labels),
        'genuine_pairs': gp,
        'impostor_pairs': ip,
        'genuine_summary': result['genuine_summary'],
        'impostor_summary': result['impostor_summary'],
        'threshold': threshold,
        'margin': float(margin),
        'at_threshold': sweep[at],
        'sweep': sweep,
        'caveats': caveats,
        'seconds': round(time.monotonic() - started, 1),
    }
