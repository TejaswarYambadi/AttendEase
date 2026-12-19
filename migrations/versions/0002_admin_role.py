"""Admin role: account active flag and session version.

Revision ID: 0002_admin_role
Revises: 0001_baseline
Create Date: 2026-12-19

Additive only. Adds two NOT NULL columns to `user` with server defaults, so
every existing row becomes active (is_active = true) with session_version 0
and is otherwise unchanged. The `admin` role needs no schema change: it is a
new value of the existing `user.role` string column.

downgrade() drops the two columns (losing which accounts were deactivated).
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0002_admin_role'
down_revision = '0001_baseline'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('user', schema=None) as batch_op:
        batch_op.add_column(sa.Column('is_active', sa.Boolean(), nullable=False,
                                      server_default=sa.true()))
        batch_op.add_column(sa.Column('session_version', sa.Integer(), nullable=False,
                                      server_default='0'))


def downgrade():
    # Loses the deactivated/active state of every account. Back up first.
    with op.batch_alter_table('user', schema=None) as batch_op:
        batch_op.drop_column('session_version')
        batch_op.drop_column('is_active')
