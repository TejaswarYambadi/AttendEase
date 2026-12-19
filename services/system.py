"""System administration helpers for the web console (M3-S5): database status, migrations,
SQLite backups, start-up auto-migration and an in-process background job registry.

Migrations are applied from the web only on SQLite, after an automatic online backup into
<instance>/backups (the newest BACKUP_KEEP are kept). On PostgreSQL the page shows the
pg_dump + `flask db upgrade` steps instead. Migration 0010 keeps its own refusal guard.

Jobs (model download, face evaluation) run in daemon threads of this process. Their state
lives in memory: a restart forgets them and, with several worker processes, the status poll
must reach the worker that started the job (fine for the single-process SQLite setup).
"""
import logging
import os
import re
import secrets
import sqlite3
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from flask import current_app
from sqlalchemy import inspect, text
from sqlalchemy.exc import SQLAlchemyError

from extensions import db

logger = logging.getLogger(__name__)

BACKUP_KEEP = 5
BACKUP_DIR_NAME = 'backups'
_BACKUP_RE = re.compile(r'^attendance-\d{8}-\d{6}(-\d+)?-[a-z-]+\.db$')
_migrate_lock = threading.Lock()


class SystemActionError(RuntimeError):
    """A system action failed; the message is safe to show to an administrator."""


# ---------------------------------------------------------------- database status

def dialect():
    return db.engine.dialect.name


def is_sqlite():
    return dialect() == 'sqlite'


def sqlite_path():
    """Absolute path of the SQLite file, or None for in-memory / other databases."""
    if not is_sqlite():
        return None
    database = db.engine.url.database
    if not database or database == ':memory:' or database.startswith('file:'):
        return None
    return os.path.abspath(database)


def _migrations_dir():
    ext = current_app.extensions.get('migrate')
    return ext.directory if ext else os.path.join(current_app.root_path, 'migrations')


def _script_directory():
    from alembic.script import ScriptDirectory
    ext = current_app.extensions['migrate']
    config = ext.migrate.get_config(_migrations_dir())
    return ScriptDirectory.from_config(config)


def migration_status():
    """{'current': [..], 'head': [..], 'pending': [(rev, doc)], 'unstamped': bool, 'error': str|None}."""
    from alembic.runtime.migration import MigrationContext
    status = {'current': [], 'head': [], 'pending': [], 'unstamped': False, 'error': None}
    try:
        script = _script_directory()
        status['head'] = list(script.get_heads())
        with db.engine.connect() as conn:
            tables = set(inspect(conn).get_table_names())
            status['current'] = list(MigrationContext.configure(conn).get_current_heads())
        status['unstamped'] = not status['current'] and bool(tables & set(db.metadata.tables))
        if not status['unstamped']:
            current = status['current'][0] if status['current'] else None
            for head in status['head']:
                for rev in script.iterate_revisions(head, current):
                    first_line = (rev.doc or '').strip().splitlines()[0] if rev.doc else ''
                    status['pending'].append((rev.revision, first_line))
            status['pending'].reverse()  # oldest first
    except Exception as exc:  # alembic / DB errors are shown, not raised
        logger.exception("Could not read the migration status")
        status['error'] = exc.__class__.__name__
    return status


def table_counts():
    """[(table, rows)] for every model table; rows is None when the table is missing."""
    counts = []
    try:
        existing = set(inspect(db.engine).get_table_names())
    except SQLAlchemyError:
        existing = set()
    for table in db.metadata.sorted_tables:
        if table.name not in existing:
            counts.append((table.name, None))
            continue
        try:
            n = db.session.execute(text(f'SELECT COUNT(*) FROM "{table.name}"')).scalar()
        except SQLAlchemyError:
            db.session.rollback()
            n = None
        counts.append((table.name, n))
    return counts


# ---------------------------------------------------------------- backups

def backup_dir():
    return os.path.join(current_app.instance_path, BACKUP_DIR_NAME)


def _online_backup(src_path, dest_path):
    """SQLite online backup API: a consistent copy even while the app is writing."""
    src = sqlite3.connect(Path(src_path).as_uri() + '?mode=ro', uri=True)
    try:
        dst = sqlite3.connect(dest_path)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def create_backup(reason='manual'):
    """Back up the SQLite database into <instance>/backups; keep the newest BACKUP_KEEP.

    Returns the backup file name. Raises SystemActionError when not on a file-based SQLite DB
    or when the copy fails.
    """
    path = sqlite_path()
    if path is None:
        raise SystemActionError("Backups can't be made here for this kind of database. Ask your IT team.")
    folder = backup_dir()
    try:
        os.makedirs(folder, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')
        name = f'attendance-{stamp}-{reason}.db'
        n = 1
        while os.path.exists(os.path.join(folder, name)):
            n += 1
            name = f'attendance-{stamp}-{n}-{reason}.db'
        _online_backup(path, os.path.join(folder, name))
    except (OSError, sqlite3.Error) as exc:
        logger.exception("Database backup failed")
        raise SystemActionError(f"The backup didn't work ({exc.__class__.__name__}). Nothing was changed.") from exc
    _prune_backups(folder)
    logger.info("Database backup written: %s", name)
    return name


def _prune_backups(folder):
    """Delete our own backup files beyond the newest BACKUP_KEEP (other files are left alone)."""
    try:
        ours = sorted((f for f in os.listdir(folder) if _BACKUP_RE.match(f)),
                      key=lambda f: os.path.getmtime(os.path.join(folder, f)), reverse=True)
        for old in ours[BACKUP_KEEP:]:
            os.remove(os.path.join(folder, old))
    except OSError:
        logger.warning("Could not prune old backups in %s", folder)


def list_backups():
    folder = backup_dir()
    try:
        names = [f for f in os.listdir(folder) if _BACKUP_RE.match(f)]
    except OSError:
        return []
    out = []
    for name in names:
        full = os.path.join(folder, name)
        try:
            st = os.stat(full)
        except OSError:
            continue
        out.append({'name': name, 'size': st.st_size,
                    'modified': datetime.fromtimestamp(st.st_mtime, timezone.utc)})
    return sorted(out, key=lambda b: b['modified'], reverse=True)


def backup_to_tempfile():
    """Online backup into a new temp file (for a download). The caller deletes it."""
    path = sqlite_path()
    if path is None:
        raise SystemActionError("Backups can't be downloaded here for this kind of database. Ask your IT team.")
    fd, tmp = tempfile.mkstemp(prefix='attendease-backup-', suffix='.db')
    os.close(fd)
    try:
        _online_backup(path, tmp)
    except (OSError, sqlite3.Error) as exc:
        _remove_quietly(tmp)
        logger.exception("Database download backup failed")
        raise SystemActionError(f"The backup didn't work ({exc.__class__.__name__}).") from exc
    return tmp


def _remove_quietly(path):
    try:
        os.remove(path)
    except OSError:
        pass


# ---------------------------------------------------------------- migrations

def _run_upgrade():
    """Alembic `upgrade head` with the app's logging restored afterwards.

    Alembic's command API is used instead of flask_migrate.upgrade(), which turns any
    failure into sys.exit(1); here a refusing migration (0010's guard) raises normally.
    migrations/env.py loads alembic.ini's logging config, which would otherwise lower the
    root logger to WARNING and replace its handlers for the rest of the process.
    """
    from alembic import command
    root = logging.getLogger()
    saved_level, saved_handlers = root.level, list(root.handlers)
    try:
        config = current_app.extensions['migrate'].migrate.get_config(_migrations_dir())
        command.upgrade(config, 'head')
    finally:
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)


def apply_migrations(reason='web'):
    """Back up (SQLite), then upgrade to head. Returns (backup_name or None, applied revisions).

    Raises SystemActionError on PostgreSQL/other engines, for an unstamped database, when the
    backup fails, or when a migration refuses (e.g. 0010's legacy-data guard).
    """
    if not is_sqlite():
        raise SystemActionError("Database updates can't be installed from here for this kind of database. "
                           'Ask your IT team (back up with pg_dump, then run flask db upgrade).')
    with _migrate_lock:
        status = migration_status()
        if status['error']:
            raise SystemActionError(f"Couldn't check the database ({status['error']}).")
        if status['unstamped']:
            raise SystemActionError('This database needs a one-time setup by your IT team before it can be updated '
                               '(flask db stamp 0001_baseline, see docs/DATABASE.md).')
        pending = [rev for rev, _ in status['pending']]
        if not pending:
            return None, []
        backup = create_backup(reason) if sqlite_path() else None
        try:
            _run_upgrade()
        except Exception as exc:
            db.session.rollback()
            logger.exception("Applying migrations failed")
            message = str(exc) if isinstance(exc, RuntimeError) and str(exc) else exc.__class__.__name__
            raise SystemActionError(f'The database update stopped: {message} '
                               f'A backup ({backup or "none"}) was made before any change.') from exc
        db.session.remove()
        return backup, pending


def cli_command_running():
    """True while a `flask <command>` other than `flask run` is loading the app.

    Start-up migration and the setup code are skipped then, so `flask db downgrade`,
    `flask db stamp` or `flask create-admin` act on the database exactly as asked.
    """
    import click
    ctx = click.get_current_context(silent=True)
    return ctx is not None and ctx.info_name != 'run'


def auto_migrate(app):
    """At start-up: migrate an empty or out-of-date SQLite database to head. Never raises.

    A database with tables but no migration history (made by the old create_all) is left
    alone and logged; non-SQLite databases are only reported. 0010's guard still applies.
    Skipped for CLI commands other than `flask run` (see cli_command_running).
    """
    if not app.config.get('AUTO_MIGRATE') or cli_command_running():
        return
    with app.app_context():
        try:
            if not is_sqlite():
                status = migration_status()
                if status['pending']:
                    logger.warning("Database is behind (%d pending migration(s)). Back it up, then run "
                                   "'flask db upgrade'.", len(status['pending']))
                return
            status = migration_status()
            if status['error'] or status['unstamped'] or not status['pending']:
                if status['unstamped']:
                    logger.error("Database has tables but no migration history; not migrating. "
                                 "See docs/DATABASE.md (flask db stamp 0001_baseline).")
                return
            empty = not status['current']
            logger.info("Applying %d pending migration(s) at start-up%s", len(status['pending']),
                        ' (new database)' if empty else '')
            if empty:
                with _migrate_lock:
                    _run_upgrade()
                db.session.remove()
            else:
                backup, _ = apply_migrations('startup')
                logger.info("Start-up migration done (backup %s)", backup)
        except Exception:
            db.session.rollback()
            logger.exception("Start-up migration did not complete; see Admin > System")


# ---------------------------------------------------------------- background jobs

JOB_MAX_AGE_SECONDS = 2 * 3600
JOB_MAX = 50


@dataclass
class Job:
    id: str
    kind: str                     # 'models' or 'face_eval'
    owner: str                    # 'user:<id>' or 'setup'
    state: str = 'running'        # running | done | error
    message: str = 'Starting...'
    percent: int = 0
    result: dict = field(default=None, repr=False)
    error: str = None
    created: float = field(default_factory=time.monotonic)

    def public(self):
        """The JSON-safe view used by the status endpoints (no result details)."""
        return {'id': self.id, 'kind': self.kind, 'state': self.state, 'message': self.message,
                'percent': self.percent, 'error': self.error}


_jobs = {}
_jobs_lock = threading.Lock()


def _prune_jobs(now):
    for jid in [j for j, job in _jobs.items()
                if job.state != 'running' and now - job.created > JOB_MAX_AGE_SECONDS]:
        _jobs.pop(jid, None)
    while len(_jobs) > JOB_MAX:
        oldest = min((j for j in _jobs.values() if j.state != 'running'), key=lambda j: j.created, default=None)
        if oldest is None:
            break
        _jobs.pop(oldest.id, None)


def running_job(kind):
    with _jobs_lock:
        return next((j for j in _jobs.values() if j.kind == kind and j.state == 'running'), None)


def get_job(job_id, owner=None):
    """The job, or None when unknown or (if owner is given) started by someone else."""
    with _jobs_lock:
        job = _jobs.get(job_id or '')
    if job is None or (owner is not None and job.owner != owner):
        return None
    return job


def start_job(kind, owner, target, *args, single=False):
    """Run target(job, *args) in a daemon thread. Returns the Job.

    single=True returns the already-running job of this kind instead of starting another.
    target must not touch the Flask app or DB session (it runs outside any app context);
    it reports through job.message / job.percent and returns a result dict.
    """
    with _jobs_lock:
        if single:
            existing = next((j for j in _jobs.values() if j.kind == kind and j.state == 'running'), None)
            if existing is not None:
                return existing
        _prune_jobs(time.monotonic())
        job = Job(id=secrets.token_urlsafe(12), kind=kind, owner=owner)
        _jobs[job.id] = job

    def runner():
        try:
            job.result = target(job, *args)
            job.percent = 100
            job.state = 'done'
        except Exception as exc:  # reported to the page; details only in the log
            job.error = _public_error(exc)
            job.state = 'error'
            logger.warning("Background job %s (%s) failed: %s", job.id, kind, exc.__class__.__name__)

    threading.Thread(target=runner, name=f'attendease-{kind}', daemon=True).start()
    return job


def _public_error(exc):
    """A message safe to show an admin: our own exception texts, else just the class name."""
    from face.errors import FaceError
    if isinstance(exc, (FaceError, ValueError, SystemActionError)) and str(exc):
        return str(exc)
    return f'Something went wrong ({exc.__class__.__name__}). Your IT team can check the server log.'


def model_download_job(job, models_dir):
    """Job target: download and verify the face models, reporting progress."""
    from face.models import MODELS, download_models
    total = sum(spec.size for spec in MODELS)
    sizes = {spec.filename: spec.size for spec in MODELS}
    done_before = {}

    def progress(filename, received, expected):
        done_before[filename] = received
        overall = sum(done_before.values())
        job.percent = min(99, int(100 * overall / total))
        job.message = f'Downloading {filename} ({received // 1024} of {expected // 1024} KB)'

    job.message = 'Checking the face recognition files...'
    result = download_models(models_dir, progress=progress)
    for name in result:
        done_before[name] = sizes.get(name, 0)
    job.message = 'Face recognition files downloaded and checked.'
    return {'files': result}


# ---------------------------------------------------------------- face data key (stored in `setting`)

def face_data_counts():
    """(templates, drafts): rows encrypted under the current face data key."""
    from models import FaceEnrollmentDraft, FaceTemplate
    return FaceTemplate.query.count(), FaceEnrollmentDraft.query.count()


def _invalidate_recognition_cache():
    from services import face_recognition
    face_recognition.invalidate_all()


def generate_face_key(via):
    """Create a new face data key and store it in the `setting` table (committed, audited).

    Refused when FACE_DATA_KEY comes from the environment (it would be ignored) or when any
    face template or enrollment draft exists: those are encrypted under the current key and
    a new key would make them unreadable. The key value is never logged, audited or returned.
    Raises SystemActionError.
    """
    from face.crypto import generate_key
    from services import settings
    from utils import audit

    if settings.face_data_key_source() == 'environment':
        raise SystemActionError('Your IT team has set the key on the server, '
                                'so no new key was made.')
    templates, drafts = face_data_counts()
    if templates or drafts:
        raise SystemActionError(
            f"Can't make a new key: face data for {templates} student(s) and {drafts} unfinished face setup(s) is "
            'locked with the current key. A new key would make it unreadable, so nothing was changed.')
    replaced = settings.face_data_key_in_database()
    try:
        settings.set_raw(settings.FACE_DATA_KEY, generate_key())
        audit.record('face.key_generate', None, 'setting', None, stored_in='database', replaced=replaced, via=via)
        db.session.commit()
    except SQLAlchemyError as exc:
        db.session.rollback()
        settings.clear_cache()
        logger.exception("Could not store a new face data key")
        raise SystemActionError('Could not save the new key. Please try again.') from exc
    _invalidate_recognition_cache()
    logger.info("A new face data key was generated and stored in the database (via %s)", via)


def remove_db_key_copy():
    """Delete the database copy of the face key once FACE_DATA_KEY (environment) is proven to match.

    The environment key must be valid and, when templates exist, must decrypt one of them.
    Raises SystemActionError; the copy is kept on any doubt.
    """
    from face.crypto import decrypt_embedding, load_key
    from face.errors import FaceDataKeyMismatch, FaceKeyError
    from models import FaceTemplate
    from services import settings
    from utils import audit

    env_key = current_app.config.get('FACE_DATA_KEY')
    if not env_key:
        raise SystemActionError('Your IT team must first set the key on the server (FACE_DATA_KEY) and restart. '
                                'The database copy was kept.')
    if not settings.face_data_key_in_database():
        raise SystemActionError('There is no database copy of the key to remove.')
    try:
        load_key(env_key)
    except FaceKeyError:
        raise SystemActionError("The server's key (FACE_DATA_KEY) is not valid. "
                                'The database copy was kept.') from None
    sample = FaceTemplate.query.order_by(FaceTemplate.id).first()
    if sample is not None:
        try:
            decrypt_embedding(sample.ciphertext, key=env_key)
        except FaceDataKeyMismatch:
            raise SystemActionError("The server's key can't read the stored face data, so it isn't "
                                    'the same key. The database copy was kept.') from None
    try:
        settings.set_raw(settings.FACE_DATA_KEY, None)
        audit.record('face.key_remove_db_copy', None, 'setting', None, verified_with_template=sample is not None)
        db.session.commit()
    except SQLAlchemyError as exc:
        db.session.rollback()
        settings.clear_cache()
        logger.exception("Could not remove the database copy of the face key")
        raise SystemActionError('Could not remove the database copy. Please try again.') from exc
    logger.info("Database copy of the face data key removed (environment key verified)")
