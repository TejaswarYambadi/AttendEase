"""Encrypted face templates (face engine v2).

Revision ID: 0007_face_templates
Revises: 0006_policy_notifications
Create Date: 2026-12-19

Additive only. Creates one new table and changes no existing table or row:

- `face_template`: one encrypted face embedding per row (`user_id` -> `user`,
  `engine` name, Fernet `ciphertext`, detector `quality`, UTC `created_at`,
  nullable `consent_id` until consent records exist), indexed on `user_id`.

The legacy `user.face_encoding` column and its data are left as they are.
Every FK, index and primary key is named so batch mode on SQLite can manage it.

downgrade() drops the table, deleting every stored face template (encrypted
biometric data). Back up first.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0007_face_templates'
down_revision = '0006_policy_notifications'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('face_template',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('engine', sa.String(length=32), nullable=False),
    sa.Column('ciphertext', sa.LargeBinary(), nullable=False),
    sa.Column('quality', sa.Float(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('consent_id', sa.Integer(), nullable=True),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_face_template_user_id_user'),
    sa.PrimaryKeyConstraint('id', name='pk_face_template')
    )
    with op.batch_alter_table('face_template', schema=None) as batch_op:
        batch_op.create_index('ix_face_template_user_id', ['user_id'], unique=False)


def downgrade():
    # Deletes every stored face template. Back up first.
    with op.batch_alter_table('face_template', schema=None) as batch_op:
        batch_op.drop_index('ix_face_template_user_id')
    op.drop_table('face_template')
