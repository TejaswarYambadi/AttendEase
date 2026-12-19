"""Biometric consent and face enrollment drafts.

Revision ID: 0008_consent
Revises: 0007_face_templates
Create Date: 2026-12-19

Additive only:

- `biometric_consent`: one row per consent given (`user_id` -> `user`,
  `notice_version`, UTC `given_at`, nullable `withdrawn_at`, `ip`), indexed on `user_id`.
- `face_enrollment_draft`: encrypted samples of an enrollment in progress
  (`user_id` -> `user`, unique per user; JSON-text `ciphertexts`; UTC `created_at`).
- `face_template.consent_id` gets a named FK to `biometric_consent.id`. The
  column already exists (nullable) and no value changes; on SQLite the table is
  rebuilt in batch mode with its data.

The legacy `user.face_encoding` column and its data are left as they are.
Every FK, index, unique constraint and primary key is named so batch mode on
SQLite can manage it.

downgrade() drops the FK and both tables, deleting every consent record and
draft. Back up first.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0008_consent'
down_revision = '0007_face_templates'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('biometric_consent',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('notice_version', sa.String(length=32), nullable=False),
    sa.Column('given_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('withdrawn_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('ip', sa.String(length=45), nullable=True),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_biometric_consent_user_id_user'),
    sa.PrimaryKeyConstraint('id', name='pk_biometric_consent')
    )
    with op.batch_alter_table('biometric_consent', schema=None) as batch_op:
        batch_op.create_index('ix_biometric_consent_user_id', ['user_id'], unique=False)

    op.create_table('face_enrollment_draft',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('ciphertexts', sa.Text(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_face_enrollment_draft_user_id_user'),
    sa.PrimaryKeyConstraint('id', name='pk_face_enrollment_draft'),
    sa.UniqueConstraint('user_id', name='uq_face_enrollment_draft_user_id')
    )

    with op.batch_alter_table('face_template', schema=None) as batch_op:
        batch_op.create_foreign_key('fk_face_template_consent_id_biometric_consent',
                                    'biometric_consent', ['consent_id'], ['id'])


def downgrade():
    # Deletes every consent record and enrollment draft. Back up first.
    with op.batch_alter_table('face_template', schema=None) as batch_op:
        batch_op.drop_constraint('fk_face_template_consent_id_biometric_consent', type_='foreignkey')
    op.drop_table('face_enrollment_draft')
    with op.batch_alter_table('biometric_consent', schema=None) as batch_op:
        batch_op.drop_index('ix_biometric_consent_user_id')
    op.drop_table('biometric_consent')
