"""Explicit setup commands that replace the old import-time side effects.

    flask init-db                                                run migrations to head (flask db upgrade)
    flask create-user --role ROLE --username U --email E         ROLE: admin, teacher or student
    flask create-admin --username U --email E                    alias: create-user --role admin
    flask face-models download [--force] | verify                fetch / check the face models (pinned SHA-256)
    flask face-key generate                                      print a new FACE_DATA_KEY to stdout
    flask face-eval DIR [--threshold T] [--csv FILE]             measure FAR/FRR on a labelled image folder

Every one of these is optional (M3-S5): the first administrator, migrations, face models,
the face data key and the evaluation are all available from the web app (/setup on a
fresh install, then Admin > System and Admin > Face evaluation). Public registration only
creates students; after setup, admins create accounts from /admin/users.

Passwords are prompted twice without echo, or taken from an environment
variable for non-interactive use. They are never echoed, printed or logged.
"""
import os

import click
from flask.cli import with_appcontext
from sqlalchemy import inspect
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.security import generate_password_hash

from extensions import db

MIN_ADMIN_PASSWORD_LENGTH = 12
ADMIN_PASSWORD_ENV = 'ATTENDEASE_ADMIN_PASSWORD'
USER_PASSWORD_ENV = 'ATTENDEASE_USER_PASSWORD'
CREATABLE_ROLES = ('admin', 'teacher', 'student')
ADMIN_ROLE = 'admin'


@click.command('init-db')
@with_appcontext
def init_db_command():
    """Bring the database schema up to date by running the migrations to head.

    A brand-new database gets every table. A database created by the old
    `create_all` must be adopted once with `flask db stamp 0001_baseline`
    first (see docs/DATABASE.md); until then init-db refuses it and changes nothing.
    """
    import models  # noqa: F401  (registers the models on db.metadata)
    from flask import current_app
    from flask_migrate import upgrade

    migrate_ext = current_app.extensions.get('migrate')
    directory = migrate_ext.directory if migrate_ext else 'migrations'
    if not os.path.isfile(os.path.join(directory, 'env.py')):
        raise click.ClickException(
            f"Migration scripts not found in '{directory}'. Restore the migrations/ folder from the repository."
        )

    # Refuse, before writing anything, to upgrade a database that already has the
    # tables but was never stamped (created by the old `create_all`).
    try:
        existing = set(inspect(db.engine).get_table_names())
    except SQLAlchemyError as exc:
        raise click.ClickException(f"Could not open the database: {exc.__class__.__name__}") from exc
    if 'alembic_version' not in existing and existing & set(db.metadata.tables):
        raise click.ClickException(
            "This database already has AttendEase tables but no migration history. "
            "Back it up, then adopt it once with 'flask db stamp 0001_baseline' (see docs/DATABASE.md)."
        )

    try:
        upgrade(directory=directory)
    except SQLAlchemyError as exc:
        raise click.ClickException(
            f"Could not initialise the database: {exc.__class__.__name__}. "
            "If the tables already exist (created before migrations), adopt the database once with "
            "'flask db stamp 0001_baseline' (see docs/DATABASE.md)."
        ) from exc
    click.echo('Database schema is up to date.')


def _read_password(env_var):
    """Take the password from `env_var`, else prompt twice without echo."""
    password = os.environ.get(env_var)
    if password is None:
        password = click.prompt('Password', hide_input=True)
        confirmation = click.prompt('Repeat password', hide_input=True)
        if password != confirmation:
            raise click.ClickException('Passwords do not match.')
    if len(password) < MIN_ADMIN_PASSWORD_LENGTH:
        raise click.ClickException(
            f'Password must be at least {MIN_ADMIN_PASSWORD_LENGTH} characters long.'
        )
    return password


def _create_user(username, email, role, password_env):
    """Validate and create one user. Raises click.ClickException (exit code 1) on any problem."""
    from models import User

    username = username.strip()
    email = email.strip()
    if not username:
        raise click.ClickException('Username must not be empty.')
    if '@' not in email:
        raise click.ClickException('Email address is not valid.')
    if role not in CREATABLE_ROLES:
        raise click.ClickException(f"Role must be one of: {', '.join(CREATABLE_ROLES)}.")

    try:
        if User.query.filter_by(username=username).first():
            raise click.ClickException(f"A user named '{username}' already exists.")
        if User.query.filter_by(email=email).first():
            raise click.ClickException('A user with that email already exists.')
    except SQLAlchemyError as exc:
        raise click.ClickException(
            'Could not query users. Run "flask init-db" first if the database is new.'
        ) from exc

    password = _read_password(password_env)

    user = User(
        username=username,
        email=email,
        password_hash=generate_password_hash(password),
        role=role,
    )
    try:
        db.session.add(user)
        db.session.flush()  # assigns user.id for the audit row (no actor: run from the CLI)
        from utils import audit
        audit.record('user.create', None, 'user', user.id, role=role, source='cli')
        db.session.commit()
    except SQLAlchemyError as exc:
        db.session.rollback()
        raise click.ClickException(f'Could not create the user: {exc.__class__.__name__}') from exc


@click.command('create-user')
@click.option('--role', required=True, type=click.Choice(CREATABLE_ROLES), help='Account role.')
@click.option('--username', required=True, help='Login name.')
@click.option('--email', required=True, help='E-mail address.')
@with_appcontext
def create_user_command(role, username, email):
    """Create an admin, teacher or student account (password prompted, or from ATTENDEASE_USER_PASSWORD)."""
    _create_user(username, email, role, USER_PASSWORD_ENV)
    click.echo(f"Created user '{username.strip()}' (role: {role}).")


@click.command('create-admin')
@click.option('--username', required=True, help='Login name for the administrator.')
@click.option('--email', required=True, help='E-mail address for the administrator.')
@with_appcontext
def create_admin_command(username, email):
    """Alias for `create-user --role admin` (password prompted, or from ATTENDEASE_ADMIN_PASSWORD)."""
    _create_user(username, email, ADMIN_ROLE, ADMIN_PASSWORD_ENV)
    click.echo(f"Created administrator '{username.strip()}' (role: {ADMIN_ROLE}).")


@click.group('face-models')
def face_models_group():
    """Download or verify the face engine models (instance/models by default)."""


@face_models_group.command('download')
@click.option('--force', is_flag=True, help='Download again even if a verified copy is present.')
@with_appcontext
def face_models_download_command(force):
    """Download the YuNet and SFace models and verify their pinned SHA-256 hashes."""
    from flask import current_app
    from face.errors import FaceError
    from face.models import download_models, resolve_models_dir

    models_dir = resolve_models_dir(current_app)
    try:
        result = download_models(models_dir, force=force)
    except FaceError as exc:
        raise click.ClickException(str(exc)) from exc
    for filename, state in result.items():
        click.echo(f'{filename}: {state} (hash verified)')
    click.echo(f'Models folder: {models_dir}')


@face_models_group.command('verify')
@with_appcontext
def face_models_verify_command():
    """Check that each model is present and matches its pinned hash (exit code 1 if not)."""
    from flask import current_app
    from face.models import resolve_models_dir, verify_models

    models_dir = resolve_models_dir(current_app)
    result = verify_models(models_dir)
    for filename, state in result.items():
        click.echo(f'{filename}: {state}')
    if any(state != 'ok' for state in result.values()):
        raise click.ClickException("Face models are not usable. Run 'flask face-models download'.")


@click.group('face-key')
def face_key_group():
    """Manage FACE_DATA_KEY, the key that encrypts stored face embeddings."""


@face_key_group.command('generate')
def face_key_generate_command():
    """Print a new FACE_DATA_KEY to stdout. It is not stored anywhere."""
    from face.crypto import generate_key

    click.echo(generate_key())
    click.echo(
        'Store this value as the FACE_DATA_KEY environment variable (for example in your secrets '
        'manager). It is not saved anywhere. Keep it safe: stored face data cannot be read '
        'without it. Changing it makes existing face templates unreadable.',
        err=True,
    )


# ---------------------------------------------------------------- face-eval (M3-S3)
# The evaluation itself lives in services.face_eval (shared with Admin > Face evaluation, M3-S5).


@click.command('face-eval')
@click.argument('directory', type=click.Path(exists=True, file_okay=False, dir_okay=True))
@click.option('--threshold', type=click.FloatRange(-1.0, 1.0), default=None,
              help='Threshold to report (default: the configured FACE_MATCH_THRESHOLD).')
@click.option('--csv', 'csv_path', type=click.Path(dir_okay=False, writable=True), default=None,
              help='Also write the threshold sweep (aggregate rates only) to this CSV file.')
@with_appcontext
def face_eval_command(directory, threshold, csv_path):
    """Measure FAR and FRR of the face engine on a labelled image folder.

    DIRECTORY holds one sub-folder per person with at least 2 images each
    (<dir>/<person>/<n>.jpg), for at least 2 people. Every image that passes the
    quality gates is embedded in memory; every pair of images is scored. Same-person
    pairs are genuine, different-person pairs impostor:

      FAR = impostor pairs scoring >= threshold / impostor pairs
      FRR = genuine pairs scoring  <  threshold / genuine pairs

    Prints the counts, FAR and FRR at the threshold and a sweep from 0.20 to 0.70.
    Images, embeddings and file names are never stored or printed; the optional CSV
    holds aggregate rates only. Needs the face models, not FACE_DATA_KEY.
    The same evaluation is available in the web app under Admin > Face evaluation.
    """
    import csv as csv_module

    from flask import current_app
    from face.errors import FaceUnavailableError
    from face.models import resolve_models_dir
    from services import face_eval
    from services import settings as face_settings

    configured = face_settings.face_match_threshold()
    margin = face_settings.face_match_margin()
    chosen = configured if threshold is None else float(threshold)
    try:
        report = face_eval.evaluate(resolve_models_dir(current_app), directory, chosen, margin)
    except face_eval.EvalLayoutError as exc:
        raise click.UsageError(str(exc)) from exc
    except face_eval.EvalDataError as exc:
        raise click.ClickException(str(exc)) from exc
    except FaceUnavailableError as exc:
        raise click.ClickException(f"{exc} Run 'flask face-models download'.") from exc

    fmt = face_eval.fmt_rate
    gp, ip = report['genuine_pairs'], report['impostor_pairs']
    at = report['at_threshold']
    echo = click.echo
    echo('Face engine evaluation (pairwise image-to-image, engine %s)' % report['engine'])
    echo('=' * 72)
    echo(f"Images found:        {report['images_found']} in {report['person_folders']} person folder(s)")
    echo(f"Images used:         {report['images_used']} ({report['usable_people']} people with >= 2 usable images)")
    skipped_text = ', '.join(f'{code} {count}' for code, count in report['skipped'].items()) or 'none'
    echo(f"Images skipped:      {report['images_skipped']} by quality gate ({skipped_text})")
    echo(f"  Failure to acquire: {fmt(report['images_skipped'], report['images_found'])} of images "
         "(not counted in FRR)")
    echo(f'Genuine pairs:       {gp}')
    echo(f'Impostor pairs:      {ip}')
    if report['genuine_summary']:
        echo('Genuine scores:      min %.3f  mean %.3f  max %.3f' % report['genuine_summary'])
    if report['impostor_summary']:
        echo('Impostor scores:     min %.3f  mean %.3f  max %.3f' % report['impostor_summary'])
    echo('')
    source = 'configured FACE_MATCH_THRESHOLD' if threshold is None else '--threshold'
    echo(f"At threshold {report['threshold']:.3f} ({source}):")
    echo(f"  FAR (false accept): {fmt(at['false_accepts'], ip)}")
    echo(f"  FRR (false reject): {fmt(at['false_rejects'], gp)}")
    echo('')
    echo('Threshold sweep:')
    echo(f'  {"threshold":>9}  {"FAR":>28}  {"FRR":>28}')
    for row in report['sweep']:
        echo(f"  {row['threshold']:9.3f}  {fmt(row['false_accepts'], ip):>28}  "
             f"{fmt(row['false_rejects'], gp):>28}")
    echo('')
    echo('Caveats:')
    for caveat in report['caveats']:
        echo(f'  - {caveat}')
    echo(f"Done in {report['seconds']:.1f}s.")

    if csv_path:
        try:
            with open(csv_path, 'w', newline='', encoding='utf-8') as handle:
                writer = csv_module.writer(handle)
                writer.writerow(['threshold', 'far', 'false_accepts', 'impostor_pairs',
                                 'frr', 'false_rejects', 'genuine_pairs', 'images_used', 'people'])
                for row in report['sweep']:
                    far = float('nan') if row['far'] is None else row['far']
                    frr = float('nan') if row['frr'] is None else row['frr']
                    writer.writerow([f"{row['threshold']:.3f}", f'{far:.6f}', row['false_accepts'], ip,
                                     f'{frr:.6f}', row['false_rejects'], gp, report['images_used'],
                                     report['usable_people']])
        except OSError as exc:
            raise click.ClickException(f'Could not write the CSV: {exc.strerror}') from exc
        echo(f'Sweep written to {csv_path} (aggregate rates only).')


def register_cli(app):
    """Attach the AttendEase CLI commands to `app.cli`."""
    app.cli.add_command(init_db_command)
    app.cli.add_command(create_user_command)
    app.cli.add_command(create_admin_command)
    app.cli.add_command(face_models_group)
    app.cli.add_command(face_key_group)
    app.cli.add_command(face_eval_command)
