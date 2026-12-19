"""Attendance policy settings and in-app notifications.

Revision ID: 0006_policy_notifications
Revises: 0005_account
Create Date: 2026-12-19

Additive only. Creates two new tables and changes no existing table or row:

- `setting`: admin-configurable key-value pairs (`late_counts_as_present`,
  `low_attendance_threshold`). Empty after the upgrade: every key uses its
  default (late counts as present, threshold 75) until an admin saves one.
- `notification`: in-app notifications (recipient, kind, title, body, link,
  UTC `created_at`, `read_at` NULL = unread), indexed on (user_id, read_at).

Every FK, index and primary key is named so batch mode on SQLite can manage it.

downgrade() drops both tables, losing every saved setting and notification.
Back up first.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0006_policy_notifications'
down_revision = '0005_account'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('setting',
    sa.Column('key', sa.String(length=64), nullable=False),
    sa.Column('value', sa.String(length=255), nullable=False),
    sa.PrimaryKeyConstraint('key', name='pk_setting')
    )

    op.create_table('notification',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('kind', sa.String(length=32), nullable=False),
    sa.Column('title', sa.String(length=200), nullable=False),
    sa.Column('body', sa.Text(), nullable=True),
    sa.Column('link', sa.String(length=255), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('read_at', sa.DateTime(timezone=True), nullable=True),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name='fk_notification_user_id_user'),
    sa.PrimaryKeyConstraint('id', name='pk_notification')
    )
    with op.batch_alter_table('notification', schema=None) as batch_op:
        batch_op.create_index('ix_notification_user_id_read_at', ['user_id', 'read_at'], unique=False)


def downgrade():
    # Loses every saved setting and notification. Back up first.
    with op.batch_alter_table('notification', schema=None) as batch_op:
        batch_op.drop_index('ix_notification_user_id_read_at')
    op.drop_table('notification')
    op.drop_table('setting')
