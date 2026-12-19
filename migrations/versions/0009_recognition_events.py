"""Face recognition event log.

Revision ID: 0009_recognition_events
Revises: 0008_consent
Create Date: 2026-12-19

Additive only: a new table `recognition_event`, one row per face recognition
attempt in an attendance session (M3-S3): `session_id` -> `attendance_session`
(ON DELETE CASCADE; the ORM also deletes rows with their session), `teacher_id`,
`matched_user_id` and `runner_up_user_id` -> `user`, `outcome`, `quality_code`,
`best_score`, `margin`, `candidates`, `latency_ms`, UTC `created_at`, and the
teacher's `resolution` / `resolved_at` of an uncertain outcome. Scores and ids
only: no image, embedding or template is stored. Indexed on `session_id` and
`created_at`. Every FK, index and the primary key is named.

No existing table or row changes; the legacy `user.face_encoding` column and its
data are left as they are.

downgrade() drops the table, deleting every recognition event. Back up first.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0009_recognition_events'
down_revision = '0008_consent'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('recognition_event',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('session_id', sa.Integer(), nullable=False),
    sa.Column('teacher_id', sa.Integer(), nullable=True),
    sa.Column('outcome', sa.String(length=16), nullable=False),
    sa.Column('quality_code', sa.String(length=32), nullable=True),
    sa.Column('best_score', sa.Float(), nullable=True),
    sa.Column('margin', sa.Float(), nullable=True),
    sa.Column('matched_user_id', sa.Integer(), nullable=True),
    sa.Column('runner_up_user_id', sa.Integer(), nullable=True),
    sa.Column('candidates', sa.Integer(), nullable=True),
    sa.Column('latency_ms', sa.Integer(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('resolution', sa.String(length=16), nullable=True),
    sa.Column('resolved_at', sa.DateTime(timezone=True), nullable=True),
    sa.ForeignKeyConstraint(['session_id'], ['attendance_session.id'],
                            name='fk_recognition_event_session_id_attendance_session', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['teacher_id'], ['user.id'], name='fk_recognition_event_teacher_id_user'),
    sa.ForeignKeyConstraint(['matched_user_id'], ['user.id'], name='fk_recognition_event_matched_user_id_user'),
    sa.ForeignKeyConstraint(['runner_up_user_id'], ['user.id'],
                            name='fk_recognition_event_runner_up_user_id_user'),
    sa.PrimaryKeyConstraint('id', name='pk_recognition_event')
    )
    with op.batch_alter_table('recognition_event', schema=None) as batch_op:
        batch_op.create_index('ix_recognition_event_session_id', ['session_id'], unique=False)
        batch_op.create_index('ix_recognition_event_created_at', ['created_at'], unique=False)


def downgrade():
    # Deletes every recognition event. Back up first.
    with op.batch_alter_table('recognition_event', schema=None) as batch_op:
        batch_op.drop_index('ix_recognition_event_created_at')
        batch_op.drop_index('ix_recognition_event_session_id')
    op.drop_table('recognition_event')
