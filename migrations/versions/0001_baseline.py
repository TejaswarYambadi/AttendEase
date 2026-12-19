"""Baseline: the AttendEase schema as created by the old `db.create_all()`.

Revision ID: 0001_baseline
Revises:
Create Date: 2026-12-19

Creates exactly the five existing tables (user, course, attendance_session,
enrollment, attendance_record) with the same columns, types and constraints.

An existing database that was created by `create_all` already has these
tables: adopt it with `flask db stamp 0001_baseline` (records the revision,
changes no table) instead of upgrading. See docs/DATABASE.md.

downgrade() is DESTRUCTIVE: it drops every table and all of their data.
"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '0001_baseline'
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    # Constraint order matches the DDL `create_all` emitted, so a new database is
    # byte-for-byte the same schema as an adopted one.
    op.create_table('user',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('username', sa.String(length=64), nullable=False),
    sa.Column('email', sa.String(length=120), nullable=False),
    sa.Column('password_hash', sa.String(length=256), nullable=False),
    sa.Column('role', sa.String(length=20), nullable=False),
    sa.Column('face_encoding', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('username'),
    sa.UniqueConstraint('email')
    )
    op.create_table('course',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('code', sa.String(length=20), nullable=False),
    sa.Column('description', sa.Text(), nullable=True),
    sa.Column('teacher_id', sa.Integer(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('code'),
    sa.ForeignKeyConstraint(['teacher_id'], ['user.id'], )
    )
    op.create_table('attendance_session',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('course_id', sa.Integer(), nullable=False),
    sa.Column('date', sa.Date(), nullable=False),
    sa.Column('start_time', sa.Time(), nullable=False),
    sa.Column('end_time', sa.Time(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('course_id', 'date'),
    sa.ForeignKeyConstraint(['course_id'], ['course.id'], )
    )
    op.create_table('enrollment',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('student_id', sa.Integer(), nullable=False),
    sa.Column('course_id', sa.Integer(), nullable=False),
    sa.Column('enrolled_at', sa.DateTime(), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('student_id', 'course_id'),
    sa.ForeignKeyConstraint(['student_id'], ['user.id'], ),
    sa.ForeignKeyConstraint(['course_id'], ['course.id'], )
    )
    op.create_table('attendance_record',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('session_id', sa.Integer(), nullable=False),
    sa.Column('student_id', sa.Integer(), nullable=False),
    sa.Column('status', sa.String(length=20), nullable=True),
    sa.Column('marked_at', sa.DateTime(), nullable=True),
    sa.Column('marked_by', sa.String(length=20), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('session_id', 'student_id'),
    sa.ForeignKeyConstraint(['session_id'], ['attendance_session.id'], ),
    sa.ForeignKeyConstraint(['student_id'], ['user.id'], )
    )


def downgrade():
    # DESTRUCTIVE: drops every AttendEase table and all data. Back up first.
    op.drop_table('attendance_record')
    op.drop_table('enrollment')
    op.drop_table('attendance_session')
    op.drop_table('course')
    op.drop_table('user')
