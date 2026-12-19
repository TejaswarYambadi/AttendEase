"""Account settings: full name and forced password change.

Revision ID: 0005_account
Revises: 0004_audit
Create Date: 2026-12-19

Additive only. Adds two columns to `user`:

- `full_name` (VARCHAR(100), nullable): every existing row gets NULL, so
  display names keep falling back to the username.
- `must_change_password` (BOOLEAN NOT NULL, server default false): every
  existing row gets false, so nobody is forced to change their password.

No existing column, constraint or row value changes.

downgrade() drops both columns (losing every full name and pending forced
change). Back up first.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0005_account'
down_revision = '0004_audit'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('user', schema=None) as batch_op:
        batch_op.add_column(sa.Column('full_name', sa.String(length=100), nullable=True))
        batch_op.add_column(sa.Column('must_change_password', sa.Boolean(), nullable=False,
                                      server_default=sa.false()))


def downgrade():
    # Loses every full name and pending forced password change. Back up first.
    with op.batch_alter_table('user', schema=None) as batch_op:
        batch_op.drop_column('must_change_password')
        batch_op.drop_column('full_name')
