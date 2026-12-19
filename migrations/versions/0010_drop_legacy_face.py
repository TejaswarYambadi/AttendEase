"""Drop the legacy face crop column.

Revision ID: 0010_drop_legacy_face
Revises: 0009_recognition_events
Create Date: 2026-12-19

DESTRUCTIVE (user-approved 2026-12-19): drops `user.face_encoding`, which held the
pre-M3 raw grayscale face crops. Face data now lives only in encrypted
`face_template` rows (face engine v2). Any crops still stored are deleted with the
column, so back up first if that matters.

upgrade() refuses to run while any crop is still stored unless the environment
variable ATTENDEASE_DROP_LEGACY_FACE=1 is set, so the data is never lost silently.

downgrade() re-adds the column empty (nullable); the dropped crops are not restored.
"""
import os

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0010_drop_legacy_face'
down_revision = '0009_recognition_events'
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    columns = {c['name'] for c in sa.inspect(bind).get_columns('user')}
    if 'face_encoding' not in columns:
        return  # already gone (e.g. a database created after this change)
    remaining = bind.execute(sa.text('SELECT COUNT(*) FROM "user" WHERE face_encoding IS NOT NULL')).scalar()
    if remaining and os.environ.get('ATTENDEASE_DROP_LEGACY_FACE') != '1':
        raise RuntimeError(
            f'{remaining} user(s) still have a legacy face crop. Back up the database, then re-run '
            'with ATTENDEASE_DROP_LEGACY_FACE=1 to drop the column and those crops.')
    with op.batch_alter_table('user', schema=None) as batch_op:
        batch_op.drop_column('face_encoding')


def downgrade():
    with op.batch_alter_table('user', schema=None) as batch_op:
        batch_op.add_column(sa.Column('face_encoding', sa.Text(), nullable=True))
