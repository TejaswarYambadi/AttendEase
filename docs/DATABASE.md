# AttendEase database and migrations

The schema is managed with [Flask-Migrate](https://flask-migrate.readthedocs.io/) (Alembic).
Migration scripts live in `migrations/versions/`. The first one, `0001_baseline`, creates
exactly the five tables the app had before migrations existed: `user`, `course`,
`attendance_session`, `enrollment` and `attendance_record`.

The database comes from `DATABASE_URL`, or defaults to SQLite at `instance/attendance.db`.
Every `flask` command below needs the app to be found, either through `wsgi.py` (the default
when you run from the project folder) or `FLASK_APP`.

## New database (no command line needed)

Start the app (`python main.py`). On SQLite it migrates an empty database to the latest
revision at start-up, writes a one-time **setup code** to the console (`Setup code: XXXX-XXXX-XXXX`)
and sends every page to `/setup`, where you enter the code, name the institution, optionally
enable face recognition and create the first administrator. `/setup` answers 404 afterwards.

Start-up migration (`AUTO_MIGRATE`, on by default; `ATTENDEASE_AUTO_MIGRATE=0` turns it off):

- runs only on SQLite, and only when the database is empty or behind the latest revision;
- takes an online backup into `instance/backups/` first when the database is not empty
  (the 5 newest automatic backups are kept);
- leaves a database that has tables but no migration history alone (adopt it, see below);
- never blocks start-up: if a migration refuses (for example `0010_drop_legacy_face` while legacy
  crops exist) the error is logged and shown in **Admin › System**.

The CLI equivalents remain available for operators:

```bash
flask init-db          # same as: flask db upgrade
flask create-admin --username admin --email admin@example.com
```

`flask init-db` runs every migration up to the latest one. Running it again is safe: it does
nothing when the schema is already current.

## Admin › System (web)

`/admin/system` (administrators only) shows the engine (SQLite or PostgreSQL), the current and
latest migration, pending migrations and row counts per table, and offers:

- **Apply pending migrations** (SQLite only): online backup into `instance/backups/` first, then
  `upgrade head`; refused on PostgreSQL, where the page shows the steps instead
  (`pg_dump`, then `flask db upgrade`). Audited as `system.migrate`.
- **Download database backup** (SQLite only): a consistent online copy streamed as a download
  (`Cache-Control: no-store`), audited as `system.backup_download`. The file holds every account,
  attendance record and encrypted face template, and the face data key if it is stored in the
  database: keep it as protected as the live database.
- Face models, the face data key and the institution name (see below and FACE_RECOGNITION.md).

Configuration edited in the web UI lives in the `setting` table, so it moves with the database.
Switching to PostgreSQL later is a `DATABASE_URL` change; no code changes are needed.

## Adopting an existing database (one time)

A database created before this change (by the old `db.create_all()`) already has the tables,
but has no record of which migration it is at. Running `upgrade` on it fails with
"table user already exists". Adopt it once instead:

```bash
# 1. Back it up first (SQLite: copy the file while the app is stopped).
cp instance/attendance.db instance/attendance.db.bak

# 2. Record that it is at the baseline. This only creates the `alembic_version`
#    table with one row; no existing table or row is changed.
flask db stamp 0001_baseline

# 3. Confirm the schema matches the models (expect "No new upgrade operations detected").
flask db check

# 4. From now on, apply new migrations with:
flask db upgrade
```

Only stamp a database whose tables were created by this app's `create_all`. Stamping a
database with a different schema hides the difference from Alembic.

**Rollback:** adopting changes nothing but the new `alembic_version` table. To undo it, restore
the backup, or drop that one table (`DROP TABLE alembic_version;`).

## Migration history

| Revision | What it does |
|---|---|
| `0001_baseline` | The five original tables. |
| `0002_admin_role` | Additive: `user.is_active` (Boolean, NOT NULL, default true) and `user.session_version` (Integer, NOT NULL, default 0). Existing rows become active with version 0; nothing else changes. Downgrade drops both columns. |
| `0003_academic_structure` | Additive: new tables `academic_year`, `term` (unique per year + name, `is_current`, `is_archived`) and `classroom`; nullable `course.term_id` and `course.classroom_id` (named FKs `fk_course_term_id_term` / `fk_course_classroom_id_classroom`, indexed). Existing courses keep both NULL ("Unassigned term"). On SQLite the `course` table is rebuilt in batch mode with its data. Downgrade drops the two columns and the three tables, losing all years, terms, classrooms and course links to them. |
| `0004_audit` | Additive: new tables `audit_log` (append-only: UTC `created_at`, nullable `actor_id` → `user`, `action` (indexed), `target_type`, `target_id`, `ip`, JSON-text `details`; indexes on `action`, `actor_id`, `created_at`) and `attendance_change` (one row per attendance write: `record_id` → `attendance_record` ON DELETE CASCADE, `old_status`, `new_status`, `source` manual/system, `changed_by` → `user`, `reason` ≤ 500, UTC `changed_at`). Every FK, index and primary key is named. No existing table or row changes. Downgrade drops both tables, losing the whole audit trail and all attendance change history. |
| `0005_account` | Additive: `user.full_name` (VARCHAR(100), nullable; existing rows NULL, so names fall back to the username) and `user.must_change_password` (Boolean, NOT NULL, server default false; set by an admin password reset, cleared when the user changes their password). No existing column or row value changes; on SQLite the `user` table is rebuilt in batch mode with its data. Downgrade drops both columns, losing every full name and pending forced change. |
| `0006_policy_notifications` | Additive: new tables `setting` (key-value; PK `pk_setting` on `key`; empty after upgrade, so every policy setting uses its default: late counts as attended, low-attendance threshold 75) and `notification` (in-app notifications: `user_id` → `user` via `fk_notification_user_id_user`, `kind`, `title` ≤ 200, `body`, internal `link` ≤ 255, UTC `created_at`, `read_at` NULL = unread; index `ix_notification_user_id_read_at` on (`user_id`, `read_at`)). No existing table or row changes. Until it is applied, pages still render (defaults are used, no unread badge), but ending a session fails and rolls back whenever a student would be notified. Downgrade drops both tables, losing every saved setting and notification. |
| `0007_face_templates` | Additive: new table `face_template` (face engine v2: `user_id` → `user` via `fk_face_template_user_id_user`, `engine` ≤ 32 (e.g. `sface-2021dec`), `ciphertext` (LargeBinary, a Fernet token of the 128-d embedding, encrypted with `FACE_DATA_KEY`), `quality` (Float, detector score), UTC `created_at`, nullable `consent_id` (no FK until consent records exist); PK `pk_face_template`; index `ix_face_template_user_id`). Several rows per user are allowed. No existing table or row changes; the legacy `user.face_encoding` column and its data stay as they are. Nothing writes to the table yet (enrollment arrives in M3-S2). Downgrade drops the table, deleting every stored face template. |
| `0008_consent` | Additive: new tables `biometric_consent` (one row per consent given: `user_id` → `user` via `fk_biometric_consent_user_id_user`, `notice_version` ≤ 32, UTC `given_at`, nullable `withdrawn_at` (NULL = in force), `ip` ≤ 45; PK `pk_biometric_consent`; index `ix_biometric_consent_user_id`) and `face_enrollment_draft` (encrypted samples of an enrollment in progress, at most one per user: `user_id` → `user` via `fk_face_enrollment_draft_user_id_user`, unique `uq_face_enrollment_draft_user_id`, JSON-text `ciphertexts`, UTC `created_at`; PK `pk_face_enrollment_draft`). Adds the named FK `fk_face_template_consent_id_biometric_consent` on the existing nullable `face_template.consent_id`; no value changes, and on SQLite `face_template` is rebuilt in batch mode with its data. No other table or row changes; the legacy `user.face_encoding` column and its data stay as they are. Downgrade drops the FK and both tables, deleting every consent record and draft (templates are kept). |

| `0009_recognition_events` | Additive: new table `recognition_event` (one row per face recognition attempt in a session: `session_id` → `attendance_session` via `fk_recognition_event_session_id_attendance_session` ON DELETE CASCADE (the ORM also deletes rows with their session), `teacher_id`, `matched_user_id` and `runner_up_user_id` → `user` (named FKs `fk_recognition_event_*_user`), `outcome` ≤ 16, `quality_code` ≤ 32, `best_score` and `margin` (Float, 3 decimals), `candidates`, `latency_ms`, UTC `created_at`, `resolution` ≤ 16 and UTC `resolved_at` for a teacher's decision on an uncertain result; PK `pk_recognition_event`; indexes `ix_recognition_event_session_id` and `ix_recognition_event_created_at`). Scores and ids only: no image, embedding or template. No existing table or row changes; the legacy `user.face_encoding` column and its data stay as they are. Downgrade drops the table, deleting every recognition event. |
| `0010_drop_legacy_face` | **Destructive (user-approved 2026-12-19):** drops `user.face_encoding`, the pre-M3 raw face crops. Upgrade refuses while any crop is still stored unless `ATTENDEASE_DROP_LEGACY_FACE=1` is set. Downgrade re-adds the column empty; dropped crops are not restored. |

After `0002_admin_role` is applied, everyone already signed in is signed out once (the session
identity now includes `session_version`). Bootstrap the first administrator with
`flask create-admin --username U --email E` (same as `flask create-user --role admin ...`).

## Audit log retention

`audit_log` and `attendance_change` only grow: the app never updates or deletes audit rows, and
has no purge job. How long to keep them (and archiving or purging older rows) is an operations
decision. Until one is made, include both tables in backups and watch their size. Note that
deleting an attendance session or course also deletes its records' `attendance_change` rows;
the `session.delete` / `course.delete` entries in `audit_log` remain.

## Notification retention

`notification` rows are never deleted by the app (marking one read only sets `read_at`). One
row is added per enrolled student below the low-attendance threshold each time a session of
their course ends, so the table grows with sessions × at-risk students. A purge policy (for
example, delete read notifications older than a year) is an operations decision; until then
include the table in backups.

## Face templates and FACE_DATA_KEY

`face_template.ciphertext` can only be read with the face data key that wrote it. The key is
resolved in this order: the `FACE_DATA_KEY` environment variable, then the `face_data_key` row of
the `setting` table (written by **Generate key** in Admin › System or the setup wizard). The web
UI never displays the key after it is created, and it is never logged or audited.

**Security:** a key stored in the same database as the templates protects against little: anyone
with the database file or a backup can decrypt them. That is accepted for the SQLite /
development phase only. For production, set `FACE_DATA_KEY` in the environment or a secrets
manager to the same key, restart, then use **Move key out of database** in Admin › System: it
deletes the database copy only after the environment key has decrypted a stored template. The
CLI alternative `flask face-key generate` prints a key to stdout and stores nothing.

Keep the key out of the repository and away from database backups.
Losing or changing the key makes every stored template unreadable ("face data key mismatch");
students would have to enroll again. A backup of `face_template` is useful only together with
the key, so store the key separately and securely. Without a key, the app still starts but face
features are reported unavailable.

### Consent and enrollment data (M3-S2)

Students enroll at `/student/face-registration`: they first consent to the notice in
`templates/student/face_notice.html` (a `biometric_consent` row records the notice version, time
and IP), then capture 3 samples. No image is stored: each picture is checked in memory and only its
encrypted embedding is kept, first in `face_enrollment_draft` (deleted on completion, on withdrawal,
or once older than 15 minutes when the next sample is captured), then as 3 `face_template` rows
linked to the consent. Withdrawing deletes the student's `face_template` and
`face_enrollment_draft` rows immediately and sets `withdrawn_at`; the `biometric_consent` rows are
kept as the record of consent given and withdrawn. Deleted rows can still exist in older backups
until those are replaced. When the notice text changes in substance, bump `NOTICE_VERSION` in
`services/face_enrollment.py`; students must then consent again before capturing new samples.

`FACE_MATCH_THRESHOLD` (default 0.363), `FACE_MATCH_MARGIN` (default 0.05) and
`FACE_SAMPLE_CONSISTENCY` (default 0.6) are cosine values. Each is read from the environment
first, then from the `setting` table (threshold and margin are saved from Admin › Face
evaluation; `face_match_threshold`, `face_match_margin`), then the default. 0.363 is the
SFace reference value from OpenCV Zoo, a starting point that has not been measured on this
deployment's data. Measure FAR/FRR on your own labelled pictures with `flask face-eval` before
relying on them; see [FACE_RECOGNITION.md](FACE_RECOGNITION.md).

### Recognition events (M3-S3)

`recognition_event` gets one row per recognition attempt while a teacher's camera runs (up to
about one per second per active session), including "no face in view" results. It holds no
biometric content, only outcomes, rounded scores and ids, but it grows quickly. Rows are deleted
with their session; otherwise the app never purges them. Decide a retention period (for example,
delete rows older than one term) as an operations decision, and include the table in backups
until then.

### Legacy face crops (M3-S4)

Retired on 2026-12-19. The pre-M3 `user.face_encoding` column (raw grayscale face crops) was
dropped by migration `0010_drop_legacy_face`, and `face_utils.py` was deleted. On the live
database, and in every committed copy of `instance/attendance.db` in git history, the column held
no data (0 rows), so no face crops were lost or remain in history. The legacy-report and
purge-legacy commands were removed with it.

The face models are not stored in the database (OpenCV loads them from files):
**Download / repair models** in Admin › System (or `flask face-models download`) puts them in
`instance/models/` (or `FACE_MODELS_DIR`) after checking their pinned SHA-256 hashes, and
**Verify** (or `flask face-models verify`) re-checks them.

## Applying new migrations

On SQLite, use **Apply pending migrations** in Admin › System (it backs up first), or let the
start-up migration do it. Manually, or on PostgreSQL:

1. Back up the database before every `upgrade`:
   - SQLite: stop the app and copy `instance/attendance.db`.
   - PostgreSQL: `pg_dump` (or an RDS snapshot when hosted on AWS).
2. Run `flask db upgrade`.
3. Check the result with `flask db current` (it shows the applied revision).

## Writing a migration (developers)

```bash
flask db migrate -m "short description"   # autogenerate from the model changes
```

Always read and hand-check the generated file in `migrations/versions/` before committing it.
Autogenerate misses some changes (renames, server defaults, data moves). Migrations must be
additive unless the change has been explicitly approved. SQLite cannot alter most columns in
place, so batch mode is on (`render_as_batch=True`) and Alembic rebuilds the table instead.
Test every new migration on a copy of the database, never on the live file.

## Downgrade warning

`flask db downgrade` runs a migration's `downgrade()`. Downgrades can drop columns, tables and
their data. **Downgrading `0001_baseline` drops every AttendEase table and all data.** Only
downgrade with a fresh backup you have checked you can restore.
