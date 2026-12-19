"""Admin system console (M3-S5): /admin/system and /admin/face-eval.

Everything that used to need the command line, from the browser:
  * database engine, migration status and row counts; "Apply pending migrations"
    (SQLite only, automatic backup first; PostgreSQL gets instructions);
  * database backup download (SQLite online backup, no-store, audited);
  * face models status, background download/repair with progress, verify;
  * face data key status, generate (stored in `setting`), move out of the database;
  * institution name;
  * face evaluation from an uploaded ZIP, and applying the chosen threshold/margin.

Admin only (`admin_required`: other roles get 403). Every POST is CSRF-checked (the ZIP
upload checks its token itself after raising the body limit). Every action is audited
without secrets; the face key value never reaches a page, JSON body, log line or audit row.
"""
import logging
import os
import shutil
import tempfile

from flask import (Blueprint, Response, current_app, flash, jsonify, redirect, render_template, request,
                   stream_with_context, url_for)
from flask_login import current_user, login_required
from flask_wtf.csrf import ValidationError, validate_csrf
from sqlalchemy.exc import SQLAlchemyError

from extensions import csrf, db
from services import face_eval
from services import settings
from services import system as system_service
from utils import audit
from utils.decorators import admin_required

logger = logging.getLogger(__name__)

bp = Blueprint('admin_system', __name__, url_prefix='/admin')

KEY_SOURCE_LABELS = {
    'environment': 'Kept on the server',
    'database': 'Kept in the database',
    None: 'Missing',
}
SOURCE_LABELS = {'environment': 'environment', 'database': 'saved here', 'default': 'default'}


def _owner():
    return f'user:{current_user.id}'


def _commit_audit(action, **details):
    """Stage an audit row and commit it on its own (for read-like actions)."""
    audit.record(action, current_user.id, 'system', None, **details)
    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("Could not save the %s audit row", action)


def _no_store(response):
    response.headers['Cache-Control'] = 'no-store, max-age=0'
    return response


# ---------------------------------------------------------------- System page

def _face_key_state():
    source = settings.face_data_key_source()
    valid = True
    if source:
        from face.crypto import load_key
        from face.errors import FaceKeyError
        try:
            load_key()
        except FaceKeyError:
            valid = False
    templates, drafts = system_service.face_data_counts()
    return {
        'source': source,
        'label': KEY_SOURCE_LABELS[source],
        'valid': valid,
        'in_database': settings.face_data_key_in_database(),
        'templates': templates,
        'drafts': drafts,
    }


def _models_state():
    from face.models import MODELS, resolve_models_dir, verify_models
    models_dir = resolve_models_dir(current_app)
    states = verify_models(models_dir)
    return {
        'files': [(spec.filename, states.get(spec.filename), spec.size) for spec in MODELS],
        'ok': all(state == 'ok' for state in states.values()),
        'job': system_service.running_job('models'),
    }


@bp.route('/system')
@login_required
@admin_required
def system():
    import face
    try:
        key_state = _face_key_state()
    except SQLAlchemyError:
        db.session.rollback()
        key_state = None
    context = {
        'engine': system_service.dialect(),
        'sqlite_file': os.path.basename(system_service.sqlite_path() or '') or None,
        'migrations': system_service.migration_status(),
        'counts': system_service.table_counts(),
        'backups': system_service.list_backups(),
        'backup_keep': system_service.BACKUP_KEEP,
        'models': _models_state(),
        'key': key_state,
        'face_status': face.status(),
        'school_name': settings.school_name(),
        'school_name_max': settings.SCHOOL_NAME_MAX,
    }
    return _no_store(current_app.make_response(render_template('admin/system.html', **context)))


@bp.route('/system/migrate', methods=['POST'])
@login_required
@admin_required
def system_migrate():
    try:
        backup, applied = system_service.apply_migrations('web')
    except system_service.SystemActionError as exc:
        _commit_audit('system.migrate', outcome='refused', engine=system_service.dialect())
        flash(str(exc), 'danger')
        return redirect(url_for('admin_system.system'))
    if not applied:
        flash('The database is already up to date.', 'info')
        return redirect(url_for('admin_system.system'))
    _commit_audit('system.migrate', outcome='applied', revisions=applied, backup=backup)
    flash(f'Database updated ({len(applied)} update(s) installed). A backup was made first: {backup}.', 'success')
    return redirect(url_for('admin_system.system'))


@bp.route('/system/backup', methods=['POST'])
@login_required
@admin_required
def system_backup():
    """Stream an online SQLite backup as a download; the temp copy is deleted afterwards."""
    try:
        tmp = system_service.backup_to_tempfile()
    except system_service.SystemActionError as exc:
        flash(str(exc), 'danger')
        return redirect(url_for('admin_system.system'))
    size = os.path.getsize(tmp)
    _commit_audit('system.backup_download', size_bytes=size)

    def stream():
        try:
            with open(tmp, 'rb') as handle:
                while True:
                    chunk = handle.read(256 * 1024)
                    if not chunk:
                        break
                    yield chunk
        finally:
            try:
                os.remove(tmp)
            except OSError:
                logger.warning("Could not delete the temporary backup copy")

    from datetime import datetime, timezone
    name = f"attendease-backup-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}.db"
    response = Response(stream_with_context(stream()), mimetype='application/vnd.sqlite3')
    response.headers['Content-Disposition'] = f'attachment; filename="{name}"'
    response.headers['Content-Length'] = str(size)
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return _no_store(response)


@bp.route('/system/school', methods=['POST'])
@login_required
@admin_required
def system_school():
    name = ' '.join((request.form.get('school_name') or '').split())
    if not name or len(name) > settings.SCHOOL_NAME_MAX:
        flash(f'Enter the school name (up to {settings.SCHOOL_NAME_MAX} characters).', 'danger')
        return redirect(url_for('admin_system.system'))
    before = settings.school_name()
    if before == name:
        flash('No changes to save.', 'info')
        return redirect(url_for('admin_system.system'))
    try:
        settings.set_value(settings.SCHOOL_NAME, name)
        audit.record('settings.update', current_user.id, 'setting', None,
                     changes={settings.SCHOOL_NAME: {'before': before, 'after': name}})
        db.session.commit()
    except (ValueError, SQLAlchemyError):
        db.session.rollback()
        settings.clear_cache()
        logger.exception("Could not save the institution name")
        flash('Could not save. Please try again.', 'danger')
        return redirect(url_for('admin_system.system'))
    flash('School name saved.', 'success')
    return redirect(url_for('admin_system.system'))


# ---------------------------------------------------------------- face models

@bp.route('/system/models/download', methods=['POST'])
@login_required
@admin_required
def models_download():
    from face.models import resolve_models_dir
    job = system_service.start_job('models', _owner(), system_service.model_download_job,
                                   resolve_models_dir(current_app), single=True)
    _commit_audit('face.models_download', job_id=job.id)
    if request.accept_mimetypes.best == 'application/json':
        return _no_store(jsonify(job.public())), 202
    flash('Download started. You can keep using the app while it runs.', 'info')
    return redirect(url_for('admin_system.system'))


@bp.route('/system/models/verify', methods=['POST'])
@login_required
@admin_required
def models_verify():
    from face.models import MODELS, ModelIntegrityError, ModelMissingError, resolve_models_dir, verify_model
    models_dir = resolve_models_dir(current_app)
    results = {}
    for spec in MODELS:
        try:
            verify_model(models_dir, spec, fresh=True)   # always re-hash
            results[spec.filename] = 'ok'
        except ModelMissingError:
            results[spec.filename] = 'missing'
        except ModelIntegrityError:
            results[spec.filename] = 'mismatch'
    _commit_audit('face.models_verify', results=results)
    if all(state == 'ok' for state in results.values()):
        flash('The face recognition files are all there and in good shape.', 'success')
    else:
        problems = ', '.join(f'{name}: {state}' for name, state in results.items() if state != 'ok')
        flash(f'Some face recognition files are missing or damaged ({problems}). Click "Download or repair".', 'danger')
    return redirect(url_for('admin_system.system'))


@bp.route('/system/jobs/<job_id>')
@login_required
@admin_required
def job_status(job_id):
    """Progress of a background job (models: any admin; evaluations: the admin who started it)."""
    job = system_service.get_job(job_id)
    if job is None or (job.kind != 'models' and job.owner != _owner()):
        return jsonify({'success': False, 'message': 'We could not find that.'}), 404
    return _no_store(jsonify(job.public()))


# ---------------------------------------------------------------- face data key

@bp.route('/system/face-key/generate', methods=['POST'])
@login_required
@admin_required
def face_key_generate():
    try:
        system_service.generate_face_key(via='system')
    except system_service.SystemActionError as exc:
        _commit_audit('face.key_generate', outcome='refused')
        flash(str(exc), 'danger')
        return redirect(url_for('admin_system.system'))
    flash('A new face data key was created and saved. It is never shown. '
          'Before real use, ask your IT team to move it to the server (see below).', 'success')
    return redirect(url_for('admin_system.system'))


@bp.route('/system/face-key/remove-db-copy', methods=['POST'])
@login_required
@admin_required
def face_key_remove_db_copy():
    try:
        system_service.remove_db_key_copy()
    except system_service.SystemActionError as exc:
        _commit_audit('face.key_remove_db_copy', outcome='refused')
        flash(str(exc), 'danger')
        return redirect(url_for('admin_system.system'))
    flash('The copy of the key in the database was removed. The server''s key is now the only copy.',
          'success')
    return redirect(url_for('admin_system.system'))


# ---------------------------------------------------------------- face evaluation

def _tuning_state():
    return {
        'threshold': settings.face_match_threshold(),
        'threshold_source': SOURCE_LABELS[settings.face_setting_source(settings.FACE_MATCH_THRESHOLD)],
        'threshold_env': settings.face_setting_source(settings.FACE_MATCH_THRESHOLD) == 'environment',
        'margin': settings.face_match_margin(),
        'margin_source': SOURCE_LABELS[settings.face_setting_source(settings.FACE_MATCH_MARGIN)],
        'margin_env': settings.face_setting_source(settings.FACE_MATCH_MARGIN) == 'environment',
    }


def _render_eval(status=200, job=None, errors=None, form=None):
    from face.models import resolve_models_dir, verify_models
    models_ok = all(s == 'ok' for s in verify_models(resolve_models_dir(current_app)).values())
    tuning = _tuning_state()
    form = form or {'threshold': f"{(job.result['threshold'] if job and job.result else tuning['threshold']):.3f}",
                    'margin': f"{tuning['margin']:.3f}"}
    html = render_template('admin/face_eval.html', job=job, report=job.result if job and job.state == 'done' else None,
                           tuning=tuning, models_ok=models_ok, errors=errors or {}, form=form,
                           max_mb=face_eval.ZIP_MAX_UPLOAD_BYTES // (1024 * 1024),
                           running=system_service.running_job('face_eval'))
    return _no_store(current_app.make_response((html, status)))


@bp.route('/face-eval')
@login_required
@admin_required
def face_eval_page():
    job = system_service.get_job(request.args.get('job'), owner=_owner()) if request.args.get('job') else None
    return _render_eval(job=job)


@bp.route('/face-eval/run', methods=['POST'])
@csrf.exempt   # the token is checked below, after the body limit is raised for this route only
@login_required
@admin_required
def face_eval_run():
    request.max_content_length = face_eval.ZIP_MAX_UPLOAD_BYTES + 64 * 1024
    try:
        validate_csrf(request.form.get('csrf_token'))
    except ValidationError as exc:
        logger.warning("CSRF check failed for the face evaluation upload: %s", exc)
        return render_template('400.html', reason='This form has expired. Go back, reload the page and try again.'), 400

    upload = request.files.get('dataset')
    if upload is None or not upload.filename:
        flash('Choose a ZIP file to upload.', 'danger')
        return _render_eval(400)
    if not upload.filename.lower().endswith('.zip'):
        flash('Upload a .zip file.', 'danger')
        return _render_eval(400)
    if system_service.running_job('face_eval'):
        flash('A test is already running. Please wait for it to finish.', 'warning')
        return _render_eval(409)
    from face.models import resolve_models_dir, verify_models
    models_dir = resolve_models_dir(current_app)
    if not all(s == 'ok' for s in verify_models(models_dir).values()):
        flash('Face recognition is not set up yet. Set it up in Admin > System first.', 'danger')
        return _render_eval(409)

    workdir = tempfile.mkdtemp(prefix='attendease-eval-')
    zip_path = os.path.join(workdir, 'upload.zip')   # fixed name: the uploaded name is never used
    try:
        upload.save(zip_path)
        size = os.path.getsize(zip_path)
        face_eval.check_zip(zip_path)
    except face_eval.ZipRejected as exc:
        shutil.rmtree(workdir, ignore_errors=True)
        _commit_audit('face.eval_run', outcome='rejected')
        flash(str(exc), 'danger')
        return _render_eval(400)
    except OSError:
        shutil.rmtree(workdir, ignore_errors=True)
        logger.exception("Could not store the evaluation upload")
        flash('Could not save the upload. Please try again.', 'danger')
        return _render_eval(500)

    job = system_service.start_job('face_eval', _owner(), face_eval.eval_zip_job, workdir, zip_path, models_dir,
                                   settings.face_match_threshold(), settings.face_match_margin())
    _commit_audit('face.eval_run', outcome='started', zip_bytes=size, job_id=job.id)
    return redirect(url_for('admin_system.face_eval_page', job=job.id))


def _parse_unit(raw, allow_zero):
    """A float in (0, 1) or [0, 1); None when invalid."""
    try:
        value = float((raw or '').strip())
    except ValueError:
        return None
    if value != value or not (0.0 <= value < 1.0) or (value == 0.0 and not allow_zero):
        return None
    return round(value, 4)


@bp.route('/face-eval/apply', methods=['POST'])
@login_required
@admin_required
def face_eval_apply():
    """Save FACE_MATCH_THRESHOLD / FACE_MATCH_MARGIN to `setting` (environment values still win)."""
    form = {'threshold': (request.form.get('threshold') or '').strip(),
            'margin': (request.form.get('margin') or '').strip()}
    threshold = _parse_unit(form['threshold'], allow_zero=False)
    margin = _parse_unit(form['margin'], allow_zero=True)
    errors = {}
    if threshold is None:
        errors['threshold'] = 'Enter a number between 0 and 1 (for example 0.400).'
    if margin is None:
        errors['margin'] = 'Enter a number from 0 up to (but not) 1.'
    if errors:
        return _render_eval(400, errors=errors, form=form)
    tuning = _tuning_state()
    if tuning['threshold_env'] or tuning['margin_env']:
        flash('These settings are set by your IT team on the server, so they can\'t be changed here.', 'danger')
        return _render_eval(409, form=form)

    changes = {}
    for key, old, new in ((settings.FACE_MATCH_THRESHOLD, tuning['threshold'], threshold),
                          (settings.FACE_MATCH_MARGIN, tuning['margin'], margin)):
        if round(old, 4) != new or settings.face_setting_source(key) == 'default':
            changes[key] = {'before': round(old, 4), 'after': new}
    try:
        settings.set_value(settings.FACE_MATCH_THRESHOLD, threshold)
        settings.set_value(settings.FACE_MATCH_MARGIN, margin)
        audit.record('face.thresholds_update', current_user.id, 'setting', None, changes=changes)
        db.session.commit()
    except (ValueError, SQLAlchemyError):
        db.session.rollback()
        settings.clear_cache()
        logger.exception("Could not save the face thresholds")
        flash('Could not save. Please try again.', 'danger')
        return _render_eval(500, form=form)
    flash(f'Saved: match score {threshold:.3f}, gap {margin:.3f}. They apply straight away.', 'success')
    return redirect(url_for('admin_system.face_eval_page'))
