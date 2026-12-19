"""Audit log and attendance change history.

Revision ID: 0004_audit
Revises: 0003_academic_structure
Create Date: 2026-12-19

Additive only. Creates two new tables and changes no existing table or row:

- `audit_log`: append-only record of who did what (utils.audit.record).
- `attendance_change`: one row per write to an attendance record (old -> new
  status, source, who, optional reason; a reason is required for corrections
  in ended sessions).

Every FK, index and primary key is named so batch mode on SQLite can manage it.

downgrade() drops both tables, losing the whole audit trail and every
attendance change history. Back up first.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0004_audit'
down_revision = '0003_academic_structure'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('audit_log',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('actor_id', sa.Integer(), nullable=True),
    sa.Column('action', sa.String(length=64), nullable=False),
    sa.Column('target_type', sa.String(length=32), nullable=True),
    sa.Column('target_id', sa.Integer(), nullable=True),
    sa.Column('ip', sa.String(length=45), nullable=True),
    sa.Column('details', sa.Text(), nullable=True),
    sa.ForeignKeyConstraint(['actor_id'], ['user.id'], name='fk_audit_log_actor_id_user'),
    sa.PrimaryKeyConstraint('id', name='pk_audit_log')
    )
    with op.batch_alter_table('audit_log', schema=None) as batch_op:
        batch_op.create_index('ix_audit_log_action', ['action'], unique=False)
        batch_op.create_index('ix_audit_log_actor_id', ['actor_id'], unique=False)
        batch_op.create_index('ix_audit_log_created_at', ['created_at'], unique=False)

    op.create_table('attendance_change',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('record_id', sa.Integer(), nullable=False),
    sa.Column('old_status', sa.String(length=20), nullable=True),
    sa.Column('new_status', sa.String(length=20), nullable=False),
    sa.Column('source', sa.String(length=20), nullable=False),
    sa.Column('changed_by', sa.Integer(), nullable=True),
    sa.Column('reason', sa.String(length=500), nullable=True),
    sa.Column('changed_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['record_id'], ['attendance_record.id'],
                            name='fk_attendance_change_record_id_attendance_record', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['changed_by'], ['user.id'], name='fk_attendance_change_changed_by_user'),
    sa.PrimaryKeyConstraint('id', name='pk_attendance_change')
    )
    with op.batch_alter_table('attendance_change', schema=None) as batch_op:
        batch_op.create_index('ix_attendance_change_record_id', ['record_id'], unique=False)


def downgrade():
    # Loses the whole audit trail and all attendance change history. Back up first.
    with op.batch_alter_table('attendance_change', schema=None) as batch_op:
        batch_op.drop_index('ix_attendance_change_record_id')
    op.drop_table('attendance_change')
    with op.batch_alter_table('audit_log', schema=None) as batch_op:
        batch_op.drop_index('ix_audit_log_created_at')
        batch_op.drop_index('ix_audit_log_actor_id')
        batch_op.drop_index('ix_audit_log_action')
    op.drop_table('audit_log')
